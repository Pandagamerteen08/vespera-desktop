"""Declarative user actions: the owner's own desktop actions, written in JSON.

Vespera already ships 60 actions. This module lets the owner add their own —
"open my notes", "start my focus playlist" — without touching Python, while
keeping every guarantee the built-in catalog has: a risk level, capability
flags, confirmation and the same gate.

What this module is
-------------------
A **loader, validator and registrar**. It reads one JSON file, refuses anything
ambiguous, and hands ready-made :class:`~vision_desktop.actions.DesktopAction`
objects to an :class:`~vision_desktop.actions.ActionRegistry`.

What this module is not
-----------------------
An executor. It never spawns a process, never imports Win32 and never decides
whether an action is allowed — that stays in ``ActionGate`` and ``ActionRouter``,
so a user action is gated exactly like a shipped one. It also never interpolates
into a shell: ``command`` is an argv list, and any argument containing a shell
metacharacter is rejected outright so a future executor that *does* use a shell
cannot be tricked by this file.

Schema
------
.. code-block:: json

    {
      "version": 1,
      "actions": [
        {
          "id": "open-notes",
          "label": "Open my notes",
          "command": ["notepad.exe", "C:\\\\Users\\\\me\\\\notes.md"],
          "category": "app",
          "risk": "intrusive",
          "description": "opens the scratch file",
          "requires": ["app_launch"],
          "confirm": true,
          "reversible": true,
          "allow_destructive": false
        }
      ]
    }

``id`` and ``label`` and ``command`` are required; everything else has a
default (``category="app"``, ``risk="intrusive"``, ``confirm=true``,
``reversible=true``). Ids are namespaced to ``user.<id>`` so a user action can
never shadow a built-in one. Unknown keys are rejected: a typo must not silently
turn a destructive action into a safe one.

Defaults are deliberately conservative: a bare entry is *intrusive* and asks for
confirmation. Reaching ``destructive`` needs ``allow_destructive`` **and**
``confirm`` in the file.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.permissions import RiskLevel
from vision_desktop.actions import (
    CAPABILITIES,
    ActionCategory,
    ActionRegistry,
    DesktopAction,
)

__all__ = [
    "MAX_USER_ACTIONS",
    "UserActionError",
    "UserActionSpec",
    "load_user_actions",
    "register_user_actions",
    "to_desktop_action",
]

#: A copy-paste file should not be able to flood the menu.
MAX_USER_ACTIONS = 32

#: Keys accepted at the top level of the file.
_TOP_LEVEL_KEYS = frozenset({"version", "actions"})

#: Keys accepted inside one action entry.
_ACTION_KEYS = frozenset(
    {
        "id",
        "label",
        "command",
        "category",
        "risk",
        "description",
        "requires",
        "confirm",
        "reversible",
        "allow_destructive",
    }
)

_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")

#: Characters that would let an argument change meaning if it ever reached a
#: shell. They are rejected instead of escaped: a user action is an argv list,
#: and no legitimate Windows shortcut needs these inside a single argument.
_SHELL_METACHARACTERS = frozenset(";&|><`$()\n\r")

DEFAULT_CATEGORY = ActionCategory.APP
DEFAULT_RISK = "intrusive"


class UserActionError(ValueError):
    """Invalid user-action file. The message names the field and the value."""


@dataclass(frozen=True, slots=True)
class UserActionSpec:
    """One validated entry from the user's action file."""

    id: str
    label: str
    command: tuple[str, ...]
    category: str = str(DEFAULT_CATEGORY)
    risk: str = DEFAULT_RISK
    description: str = ""
    requires: tuple[str, ...] = ()
    confirm: bool = True
    allow_destructive: bool = False
    reversible: bool = True

    @property
    def action_id(self) -> str:
        """The namespaced id the registry sees."""

        return f"user.{self.id}"

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "action_id": self.action_id,
            "label": self.label,
            "command": list(self.command),
            "category": self.category,
            "risk": RiskLevel.parse(self.risk).name,
            "description": self.description,
            "requires": list(self.requires),
            "confirm": self.confirm,
            "reversible": self.reversible,
            "allow_destructive": self.allow_destructive,
        }


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------
def _as_mapping(value: Any, *, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise UserActionError(f"{where} must be an object, got {type(value).__name__}")
    return value


def _reject_unknown(entry: dict[str, Any], allowed: frozenset[str], *, where: str) -> None:
    unknown = sorted(set(entry) - allowed)
    if unknown:
        raise UserActionError(
            f"{where} has unknown key(s) {unknown}; expected a subset of {sorted(allowed)}"
        )


def _string(entry: dict[str, Any], key: str, *, where: str, default: str | None = None) -> str:
    value = entry.get(key, default)
    if not isinstance(value, str):
        raise UserActionError(f"{where}.{key} must be a string, got {value!r}")
    return value


def _boolean(entry: dict[str, Any], key: str, *, where: str, default: bool) -> bool:
    value = entry.get(key, default)
    if not isinstance(value, bool):
        raise UserActionError(f"{where}.{key} must be true or false, got {value!r}")
    return value


def _command(entry: dict[str, Any], *, where: str) -> tuple[str, ...]:
    raw = entry.get("command")
    if not isinstance(raw, list) or not raw:
        raise UserActionError(f"{where}.command must be a non-empty list of strings")
    argv: list[str] = []
    for index, part in enumerate(raw):
        if not isinstance(part, str):
            raise UserActionError(f"{where}.command[{index}] must be a string, got {part!r}")
        if not part.strip():
            raise UserActionError(f"{where}.command[{index}] is empty")
        bad = sorted(set(part) & _SHELL_METACHARACTERS)
        if bad:
            raise UserActionError(
                f"{where}.command[{index}] contains shell metacharacter(s) {bad}: {part!r}; "
                "write one argv entry per argument instead"
            )
        argv.append(part)
    return tuple(argv)


def _requires(entry: dict[str, Any], *, where: str) -> tuple[str, ...]:
    raw = entry.get("requires", [])
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise UserActionError(f"{where}.requires must be a list of capability names")
    unknown = sorted(set(raw) - CAPABILITIES)
    if unknown:
        raise UserActionError(
            f"{where}.requires names unknown capabilitie(s) {unknown}; "
            f"expected a subset of {sorted(CAPABILITIES)}"
        )
    return tuple(raw)


def _parse_action(raw: Any, *, index: int) -> UserActionSpec:
    where = f"actions[{index}]"
    entry = _as_mapping(raw, where=where)
    _reject_unknown(entry, _ACTION_KEYS, where=where)

    action_id = _string(entry, "id", where=where).strip()
    if not _ID_PATTERN.match(action_id):
        raise UserActionError(
            f"{where}.id must match [a-z0-9][a-z0-9_-]{{1,39}}, got {action_id!r}"
        )

    label = _string(entry, "label", where=where).strip()
    if not label:
        raise UserActionError(f"{where}.label must not be empty")
    if len(label) > 80:
        raise UserActionError(f"{where}.label is longer than 80 characters: {label!r}")

    command = _command(entry, where=where)

    raw_category = _string(entry, "category", where=where, default=str(DEFAULT_CATEGORY))
    try:
        category = ActionCategory(raw_category)
    except ValueError as exc:
        raise UserActionError(
            f"{where}.category {raw_category!r} is not one of "
            f"{[str(item) for item in ActionCategory]}"
        ) from exc

    raw_risk = _string(entry, "risk", where=where, default=DEFAULT_RISK).strip().lower()
    try:
        risk = RiskLevel.parse(raw_risk)
    except ValueError as exc:
        raise UserActionError(
            f"{where}.risk {raw_risk!r} is not one of safe|playful|intrusive|destructive"
        ) from exc

    confirm = _boolean(entry, "confirm", where=where, default=True)
    reversible = _boolean(entry, "reversible", where=where, default=True)
    allow_destructive = _boolean(entry, "allow_destructive", where=where, default=False)

    if risk is RiskLevel.DESTRUCTIVE and not (allow_destructive and confirm):
        raise UserActionError(
            f"{where} is destructive; it needs allow_destructive=true and confirm=true"
        )

    description = _string(entry, "description", where=where, default="")

    return UserActionSpec(
        id=action_id,
        label=label,
        command=command,
        category=str(category),
        risk=risk.name.lower(),
        description=description,
        requires=_requires(entry, where=where),
        confirm=confirm,
        allow_destructive=allow_destructive,
        reversible=reversible,
    )


def load_user_actions(path: Path) -> tuple[UserActionSpec, ...]:
    """Read and validate the action file.

    A missing file is not an error — it means "no user actions". Anything else
    that is wrong raises :class:`UserActionError`, because a half-understood
    permission file is worse than none.
    """

    path = Path(path)
    if not path.exists():
        return ()
    if path.is_dir():
        raise UserActionError(f"{path} is a directory, expected a JSON file")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise UserActionError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UserActionError(f"{path} is not valid JSON: {exc}") from exc

    root = _as_mapping(document, where="document")
    _reject_unknown(root, _TOP_LEVEL_KEYS, where="document")
    version = root.get("version")
    if not isinstance(version, int) or version != 1:
        raise UserActionError(f"document.version must be 1, got {version!r}")

    raw_actions = root.get("actions", [])
    if not isinstance(raw_actions, list):
        raise UserActionError("document.actions must be a list")
    if len(raw_actions) > MAX_USER_ACTIONS:
        raise UserActionError(
            f"document.actions has {len(raw_actions)} entries; the limit is {MAX_USER_ACTIONS}"
        )

    specs: list[UserActionSpec] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_actions):
        spec = _parse_action(raw, index=index)
        folded = spec.id.casefold()
        if folded in seen:
            raise UserActionError(f"duplicate action id {spec.id!r} in document.actions")
        seen.add(folded)
        specs.append(spec)
    return tuple(specs)


def to_desktop_action(spec: UserActionSpec) -> DesktopAction:
    """Convert a validated spec into the real ``DesktopAction`` type."""

    return DesktopAction(
        id=spec.action_id,
        label=spec.label,
        category=ActionCategory(spec.category),
        risk=RiskLevel.parse(spec.risk),
        description=spec.description or f"User-defined action: {spec.label}",
        requires=spec.requires,
        reversible=spec.reversible,
        confirm=spec.confirm,
    )


def register_user_actions(registry: ActionRegistry, path: Path) -> int:
    """Validate the whole file, then register it. Returns the number added.

    Everything is validated before the first registration, so a file that fails
    on its last entry leaves the registry untouched.
    """

    specs = load_user_actions(path)
    actions = [to_desktop_action(spec) for spec in specs]

    existing = set(registry.ids())
    for action in actions:
        if action.id in existing:
            raise UserActionError(f"action id {action.id!r} is already registered")

    for action in actions:
        registry.register(action)
    return len(actions)
