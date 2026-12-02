"""Relationship-gated wardrobe and visual intimacy states.

Outfits unlock with the persisted intimacy tier. Everything is local to one
machine and the user can always inspect or override a state from the right-click
menu; the gate exists so progression feels earned rather than to hide content
from the owner of the PC.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Outfit:
    id: str
    label: str
    min_tier: int
    description: str
    tags: tuple[str, ...] = ()

    def unlocked_at(self, tier: int) -> bool:
        return tier >= self.min_tier


#: Ordered from everyday to intimate. Tiers mirror ``RelationshipStateMachine``.
OUTFITS: tuple[Outfit, ...] = (
    Outfit(
        "academy_uniform",
        "Academy uniform",
        0,
        "Default buttoned blazer and pleated skirt — guarded first-meeting energy.",
        ("default", "school"),
    ),
    Outfit(
        "casual_hoodie",
        "Oversized hoodie",
        1,
        "An oversized hoodie she 'borrowed' from him. Relaxed, off-duty.",
        ("casual", "cozy"),
    ),
    Outfit(
        "date_dress",
        "Date dress",
        2,
        "A simple dark dress reserved for evenings when he actually pays attention.",
        ("formal", "date"),
    ),
    Outfit(
        "loungewear",
        "Loungewear",
        3,
        "Soft loungewear for long late-night sessions. Comfortable and close.",
        ("casual", "intimate"),
    ),
    Outfit(
        "sleepwear",
        "Sleepwear",
        4,
        "For the hours when the house is quiet and the monitor is the only light.",
        ("intimate", "night"),
    ),
    Outfit(
        "intimate_loungewear",
        "Intimate loungewear",
        5,
        "Reserved for a fully earned bond; she chooses when to wear it.",
        ("intimate", "bond"),
    ),
)

OUTFITS_BY_ID = {outfit.id: outfit for outfit in OUTFITS}
DEFAULT_OUTFIT_ID = OUTFITS[0].id


class OutfitLockedError(PermissionError):
    """Raised when an outfit is selected before its intimacy tier is reached."""


class WardrobeController:
    """Tracks the current outfit and enforces tier gating."""

    def __init__(
        self,
        *,
        tier: int = 0,
        outfit_id: str | None = None,
        allow_override: bool = True,
    ) -> None:
        self._tier = max(0, min(5, int(tier)))
        self._allow_override = allow_override
        self._override: str | None = None
        self._current = DEFAULT_OUTFIT_ID
        if outfit_id is not None:
            self.equip(outfit_id, force=allow_override)

    @property
    def tier(self) -> int:
        return self._tier

    @property
    def current(self) -> Outfit:
        return OUTFITS_BY_ID[self._override or self._current]

    @property
    def override(self) -> str | None:
        return self._override

    def set_tier(self, tier: int) -> Outfit:
        self._tier = max(0, min(5, int(tier)))
        # Never leave her in an outfit the new tier has not unlocked.
        if OUTFITS_BY_ID[self._current].min_tier > self._tier:
            self._current = DEFAULT_OUTFIT_ID
        if self._override and OUTFITS_BY_ID[self._override].unlocked_at(self._tier):
            # An override that becomes legitimately unlocked stops being an override.
            self._current = self._override
            self._override = None
        # A still-locked override is an explicit user choice; keep it until it
        # unlocks naturally or he clears it.
        return self.current

    def available(self) -> tuple[Outfit, ...]:
        return tuple(outfit for outfit in OUTFITS if outfit.unlocked_at(self._tier))

    def locked(self) -> tuple[Outfit, ...]:
        return tuple(outfit for outfit in OUTFITS if not outfit.unlocked_at(self._tier))

    def equip(self, outfit_id: str, *, force: bool = False) -> Outfit:
        try:
            outfit = OUTFITS_BY_ID[outfit_id]
        except KeyError as exc:
            raise ValueError(
                f"unknown outfit {outfit_id!r}; expected one of {sorted(OUTFITS_BY_ID)}"
            ) from exc
        if not outfit.unlocked_at(self._tier):
            if not (force and self._allow_override):
                raise OutfitLockedError(
                    f"outfit {outfit_id!r} unlocks at intimacy tier {outfit.min_tier} "
                    f"(current tier {self._tier})"
                )
            self._override = outfit_id
            return outfit
        self._override = None
        self._current = outfit_id
        return outfit

    def clear_override(self) -> Outfit:
        self._override = None
        return self.current

    def progression(self) -> dict[str, object]:
        next_outfit = next(
            (outfit for outfit in OUTFITS if not outfit.unlocked_at(self._tier)), None
        )
        return {
            "tier": self._tier,
            "current": self.current.id,
            "available": [outfit.id for outfit in self.available()],
            "locked": [outfit.id for outfit in self.locked()],
            "next_unlock": next_outfit.id if next_outfit else None,
            "next_unlock_tier": next_outfit.min_tier if next_outfit else None,
            "override": self._override,
        }

    @staticmethod
    def validate_catalog(outfits: Iterable[Outfit] = OUTFITS) -> None:
        """Guard against duplicate ids or tiers outside 0..5 at import time."""

        seen: set[str] = set()
        for outfit in outfits:
            if outfit.id in seen:
                raise ValueError(f"duplicate outfit id {outfit.id!r}")
            if not 0 <= outfit.min_tier <= 5:
                raise ValueError(f"outfit {outfit.id!r} has invalid tier {outfit.min_tier}")
            seen.add(outfit.id)
