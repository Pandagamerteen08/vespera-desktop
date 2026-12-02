"""Persistent, validated user settings layered over the shipped defaults.

Only *overrides* are written to disk. On every run the store rebuilds a
:class:`core.config.RuntimeConfig` from ``config/vespera.default.toml`` plus the
stored overrides, so an upgrade that changes a default still reaches users who
never touched that setting.

Writes are atomic (temp file + ``os.replace``) and every mutation is validated
before it is applied: an invalid right-click menu change raises ``SettingsError``
(``ValueError``) and leaves both memory and disk untouched. A corrupt file is
quarantined to ``<path>.bak`` and the store starts from defaults instead of
refusing to launch.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, fields, replace
from pathlib import Path
from typing import Any

from core.config import (
    SUPPORTED_ENGINES,
    SUPPORTED_FPS,
    SUPPORTED_LANGUAGES,
    SUPPORTED_RESOLUTIONS,
    RuntimeConfig,
    load_profiles,
    load_runtime_config,
)
from core.permissions import ControlLevel, Permissions

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
SETTINGS_SECTIONS: frozenset[str] = frozenset(
    {"core", "avatar", "voice", "persona", "permissions"}
)
_PERMISSION_BOOL_FIELDS: tuple[str, ...] = tuple(
    field.name for field in fields(Permissions) if field.name != "control_level"
)

ChangeCallback = Callable[[str, Mapping[str, Any]], None]


class SettingsError(ValueError):
    """Raised for an unknown key or an out-of-range value. Nothing is mutated."""


# ---------------------------------------------------------------------------
# primitive validators
# ---------------------------------------------------------------------------
def _require_bool(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f"{key} must be true or false, got {value!r}")
    return value


def _require_int(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsError(f"{key} must be an integer, got {value!r}")
    return value


def _require_number(key: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingsError(f"{key} must be a number, got {value!r}")
    return float(value)


def _require_str(key: str, value: Any) -> str:
    if not isinstance(value, str):
        raise SettingsError(f"{key} must be a string, got {value!r}")
    text = value.strip()
    if not text:
        raise SettingsError(f"{key} must not be empty")
    return text


def _reject_unknown(changes: Mapping[str, Any], allowed: frozenset[str], section: str) -> None:
    unknown = set(changes) - allowed
    if unknown:
        raise SettingsError(
            f"unknown {section} setting(s): {', '.join(sorted(unknown))}; "
            f"allowed: {', '.join(sorted(allowed))}"
        )


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------
class SettingsStore:
    """Validated, persistent overrides for the runtime configuration."""

    def __init__(
        self,
        path: str | Path = "var/settings.json",
        *,
        base: RuntimeConfig | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path)
        self._base = base or load_runtime_config()
        self._clock = clock
        self._overrides: dict[str, dict[str, Any]] = {}
        self._subscribers: list[ChangeCallback] = []
        self._loaded = False
        self.last_error: str | None = None
        self.corrupt_backup: Path | None = None
        self.load()

    # -- lifecycle ----------------------------------------------------------
    def load(self) -> SettingsStore:
        """Load overrides once; missing files simply mean "all defaults"."""

        if self._loaded:
            return self
        self._loaded = True
        if not self.path.exists():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            overrides = self._parse(raw)
        except Exception as exc:
            self._quarantine(exc)
            return self
        self._overrides = overrides
        return self

    def _parse(self, raw: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(raw, dict):
            raise SettingsError("settings file must contain a JSON object")
        version = raw.get("schema_version", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise SettingsError(f"unsupported settings schema_version {version!r}")
        overrides = raw.get("overrides", {})
        if not isinstance(overrides, dict):
            raise SettingsError("settings 'overrides' must be an object")

        parsed: dict[str, dict[str, Any]] = {}
        for section, values in overrides.items():
            if section not in SETTINGS_SECTIONS:
                raise SettingsError(f"unknown settings section {section!r}")
            if not isinstance(values, dict):
                raise SettingsError(f"settings section {section!r} must be an object")
            validator = getattr(self, f"_validate_{section}")
            parsed[section] = validator(dict(values))
        return parsed

    def _quarantine(self, exc: BaseException) -> None:
        backup = Path(str(self.path) + ".bak")
        self.last_error = f"{type(exc).__name__}: {exc}"
        try:
            os.replace(self.path, backup)
            self.corrupt_backup = backup
        except OSError:
            self.corrupt_backup = None
            log.warning("could not move corrupt settings aside", exc_info=True)
        self._overrides = {}
        log.warning("settings file quarantined: %s", self.last_error)

    def save(self) -> Path:
        """Write the overrides atomically and return the file path."""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": round(float(self._clock()), 3),
            "overrides": self._overrides,
        }
        handle, tmp_name = tempfile.mkstemp(
            prefix=".vespera-settings-", suffix=".tmp", dir=self.path.parent
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with suppress(OSError):
                tmp.unlink()
            raise
        return self.path

    def reset(self) -> dict[str, Any]:
        """Drop every override and remove the file (defaults only)."""

        self._overrides.clear()
        with suppress(FileNotFoundError):
            self.path.unlink()
        self.last_error = None
        self.corrupt_backup = None
        self._notify("*", {})
        return self.snapshot()

    # -- notifications ------------------------------------------------------
    def subscribe(self, callback: ChangeCallback) -> Callable[[], None]:
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            with suppress(ValueError):
                self._subscribers.remove(callback)

        return unsubscribe

    def _notify(self, section: str, changes: Mapping[str, Any]) -> None:
        for callback in tuple(self._subscribers):
            try:
                callback(section, dict(changes))
            except Exception:  # pragma: no cover - a bad subscriber must not break settings
                log.exception("settings subscriber failed")

    # -- commit -------------------------------------------------------------
    def _commit(self, section: str, changes: Mapping[str, Any]) -> None:
        if not changes:
            return
        previous = self._overrides
        merged = {name: dict(values) for name, values in previous.items()}
        merged.setdefault(section, {}).update(changes)
        self._overrides = merged
        try:
            self.save()
        except Exception:
            self._overrides = previous
            raise
        self._notify(section, changes)

    # -- section views ------------------------------------------------------
    @property
    def overrides(self) -> dict[str, dict[str, Any]]:
        return {section: dict(values) for section, values in self._overrides.items()}

    def to_runtime(self) -> RuntimeConfig:
        """Materialise the base config with overrides applied."""

        core_overrides = dict(self._overrides.get("core", {}))
        avatar_overrides = dict(self._overrides.get("avatar", {}))
        voice_overrides = dict(self._overrides.get("voice", {}))
        persona_overrides = dict(self._overrides.get("persona", {}))
        permission_overrides = dict(self._overrides.get("permissions", {}))

        if "secondary_languages" in voice_overrides:
            voice_overrides["secondary_languages"] = tuple(
                str(code) for code in voice_overrides["secondary_languages"]
            )
        if "control_level" in permission_overrides:
            permission_overrides["control_level"] = ControlLevel(
                str(permission_overrides["control_level"])
            )

        return replace(
            self._base,
            core=replace(self._base.core, **core_overrides),
            avatar=replace(self._base.avatar, **avatar_overrides),
            voice=replace(self._base.voice, **voice_overrides),
            persona=replace(self._base.persona, **persona_overrides),
            permissions=replace(self._base.permissions, **permission_overrides),
        )

    def snapshot(self) -> dict[str, Any]:
        runtime = self.to_runtime()
        return {
            "schema_version": SCHEMA_VERSION,
            "path": str(self.path),
            "overrides": self.overrides,
            "core": {
                "hardware_tier": runtime.core.hardware_tier,
                "log_level": runtime.core.log_level,
                "data_dir": runtime.core.data_dir,
            },
            "avatar": dict(asdict(runtime.avatar)),
            "voice": {
                **asdict(runtime.voice),
                "secondary_languages": list(runtime.voice.secondary_languages),
            },
            "persona": dict(asdict(runtime.persona)),
            "permissions": runtime.permissions.as_dict(),
            "safety": {
                "kill_switch": runtime.safety.kill_switch,
                "auto_restart": runtime.safety.auto_restart,
            },
            "last_error": self.last_error,
            "corrupt_backup": str(self.corrupt_backup) if self.corrupt_backup else None,
        }

    def as_menu_state(self) -> dict[str, Any]:
        """Values the right-click customization menu binds to."""

        runtime = self.to_runtime()
        return {
            "fps": runtime.avatar.fps,
            "resolution": runtime.avatar.resolution,
            "scale": runtime.avatar.scale,
            "always_on_top": runtime.avatar.always_on_top,
            "click_through": runtime.avatar.click_through,
            "subtitles": runtime.voice.subtitles,
            "primary_language": runtime.voice.primary_language,
            "secondary_languages": list(runtime.voice.secondary_languages),
            "persona": dict(asdict(runtime.persona)),
            "permissions": runtime.permissions.as_dict(),
            "control_level": str(runtime.permissions.control_level),
            "tier": runtime.core.hardware_tier,
            "kill_switch": runtime.safety.kill_switch,
        }

    # -- avatar -------------------------------------------------------------
    def update_avatar(self, **changes: Any) -> dict[str, Any]:
        clean = self._validate_avatar(dict(changes))
        self._commit("avatar", clean)
        return dict(asdict(self.to_runtime().avatar))

    def _validate_avatar(self, changes: dict[str, Any]) -> dict[str, Any]:
        allowed = frozenset(
            {
                "name",
                "model_path",
                "engine",
                "resolution",
                "fps",
                "scale",
                "always_on_top",
                "click_through",
                "idle_motion",
            }
        )
        _reject_unknown(changes, allowed, "avatar")
        clean: dict[str, Any] = dict(changes)
        for key in ("name", "model_path"):
            if key in clean:
                clean[key] = _require_str(key, clean[key])
        if "engine" in clean:
            engine = _require_str("engine", clean["engine"]).lower()
            if engine not in SUPPORTED_ENGINES:
                raise SettingsError(
                    f"avatar.engine must be one of {sorted(SUPPORTED_ENGINES)}, got {engine!r}"
                )
            clean["engine"] = engine
        if "resolution" in clean:
            resolution = _require_str("resolution", clean["resolution"]).lower()
            if resolution not in SUPPORTED_RESOLUTIONS:
                raise SettingsError(
                    "avatar.resolution must be one of "
                    f"{sorted(SUPPORTED_RESOLUTIONS)}, got {resolution!r}"
                )
            clean["resolution"] = resolution
        if "fps" in clean:
            fps = _require_int("fps", clean["fps"])
            if fps not in SUPPORTED_FPS:
                raise SettingsError(
                    f"avatar.fps must be one of {sorted(SUPPORTED_FPS)}, got {fps}"
                )
            clean["fps"] = fps
        if "scale" in clean:
            scale = _require_number("scale", clean["scale"])
            if not 0.25 <= scale <= 3.0:
                raise SettingsError(f"avatar.scale must be between 0.25 and 3.0, got {scale}")
            clean["scale"] = scale
        for key in ("always_on_top", "click_through", "idle_motion"):
            if key in clean:
                clean[key] = _require_bool(key, clean[key])
        return clean

    # -- voice --------------------------------------------------------------
    def update_voice(self, **changes: Any) -> dict[str, Any]:
        clean = self._validate_voice(dict(changes))
        self._commit("voice", clean)
        runtime = self.to_runtime()
        return {
            **asdict(runtime.voice),
            "secondary_languages": list(runtime.voice.secondary_languages),
        }

    def _validate_voice(self, changes: dict[str, Any]) -> dict[str, Any]:
        allowed = frozenset(
            {
                "stt_model",
                "tts_engine",
                "primary_language",
                "secondary_languages",
                "subtitles",
                "barge_in",
                "self_speech_gate_ms",
                "vad_threshold",
            }
        )
        _reject_unknown(changes, allowed, "voice")
        clean: dict[str, Any] = dict(changes)
        for key in ("stt_model", "tts_engine"):
            if key in clean:
                clean[key] = _require_str(key, clean[key])

        current = self.to_runtime().voice
        primary = current.primary_language
        if "primary_language" in clean:
            primary = _require_str("primary_language", clean["primary_language"]).lower()
            if primary not in SUPPORTED_LANGUAGES:
                raise SettingsError(
                    f"unsupported primary_language {primary!r}; "
                    f"supported: {sorted(SUPPORTED_LANGUAGES)}"
                )
            clean["primary_language"] = primary

        secondary = list(current.secondary_languages)
        secondary_provided = "secondary_languages" in clean
        if secondary_provided:
            raw = clean["secondary_languages"]
            if not isinstance(raw, (list, tuple)) or not all(
                isinstance(code, str) for code in raw
            ):
                raise SettingsError("secondary_languages must be a list of language codes")
            secondary = [code.strip().lower() for code in raw if code.strip()]
            if len(set(secondary)) != len(secondary):
                raise SettingsError("secondary_languages must not contain duplicates")
            unsupported = [code for code in secondary if code not in SUPPORTED_LANGUAGES]
            if unsupported:
                raise SettingsError(
                    f"unsupported secondary language(s): {', '.join(unsupported)}; "
                    f"supported: {sorted(SUPPORTED_LANGUAGES)}"
                )
            clean["secondary_languages"] = secondary
        if primary in secondary:
            if secondary_provided:
                raise SettingsError(
                    f"primary_language {primary!r} must not also appear in secondary_languages"
                )
            # Promoting a secondary language to primary should not require the
            # caller to also pass the rewritten secondary list.
            secondary = [code for code in secondary if code != primary]
            clean["secondary_languages"] = secondary

        if "subtitles" in clean:
            clean["subtitles"] = _require_bool("subtitles", clean["subtitles"])
        if "barge_in" in clean:
            clean["barge_in"] = _require_bool("barge_in", clean["barge_in"])
        if "self_speech_gate_ms" in clean:
            gate = _require_int("self_speech_gate_ms", clean["self_speech_gate_ms"])
            if not 0 <= gate <= 1500:
                raise SettingsError(
                    f"self_speech_gate_ms must be between 0 and 1500, got {gate}"
                )
            clean["self_speech_gate_ms"] = gate
        if "vad_threshold" in clean:
            threshold = _require_number("vad_threshold", clean["vad_threshold"])
            if not 0.0 <= threshold <= 1.0:
                raise SettingsError(f"vad_threshold must be between 0 and 1, got {threshold}")
            clean["vad_threshold"] = threshold
        return clean

    # -- persona ------------------------------------------------------------
    def update_persona(
        self,
        *,
        tsundere: float | None = None,
        dere: float | None = None,
        yandere: float | None = None,
        proactivity: float | None = None,
    ) -> dict[str, Any]:
        changes = {
            key: value
            for key, value in {
                "tsundere": tsundere,
                "dere": dere,
                "yandere": yandere,
                "proactivity": proactivity,
            }.items()
            if value is not None
        }
        clean = self._validate_persona(changes)
        self._commit("persona", clean)
        return dict(asdict(self.to_runtime().persona))

    def _validate_persona(self, changes: dict[str, Any]) -> dict[str, Any]:
        allowed = frozenset({"tsundere", "dere", "yandere", "proactivity"})
        _reject_unknown(changes, allowed, "persona")
        clean: dict[str, Any] = {}
        for key, value in changes.items():
            number = _require_number(key, value)
            # Sliders are clamped rather than rejected so dragging past an end
            # stop behaves like a UI control instead of throwing.
            clean[key] = round(min(1.0, max(0.0, number)), 4)
        return clean

    # -- permissions --------------------------------------------------------
    def set_permission(self, name: str, value: Any) -> dict[str, Any]:
        clean = self._validate_permission(name, value)
        self._commit("permissions", clean)
        return self.to_runtime().permissions.as_dict()

    def update_permissions(self, **changes: Any) -> dict[str, Any]:
        if not changes:
            return self.to_runtime().permissions.as_dict()
        clean: dict[str, Any] = {}
        for name, value in changes.items():
            clean.update(self._validate_permission(name, value))
        self._commit("permissions", clean)
        return self.to_runtime().permissions.as_dict()

    def _validate_permission(self, name: str, value: Any) -> dict[str, Any]:
        if name == "control_level":
            if not isinstance(value, (str, ControlLevel)):
                raise SettingsError(f"control_level must be a string, got {value!r}")
            try:
                level = ControlLevel(str(value).lower())
            except ValueError as exc:
                raise SettingsError(
                    f"control_level must be one of {[str(item) for item in ControlLevel]}, "
                    f"got {value!r}"
                ) from exc
            return {"control_level": str(level)}
        if name not in _PERMISSION_BOOL_FIELDS:
            raise SettingsError(
                f"unknown permission {name!r}; expected control_level or one of "
                f"{', '.join(_PERMISSION_BOOL_FIELDS)}"
            )
        return {name: _require_bool(f"permissions.{name}", value)}

    # -- hardware tier ------------------------------------------------------
    def set_tier(self, tier: str) -> str:
        if not isinstance(tier, str):
            raise SettingsError(f"tier must be a string, got {tier!r}")
        candidate = tier.strip()
        if candidate != "auto":
            profiles = load_profiles()
            if candidate not in profiles:
                raise SettingsError(
                    f"unknown hardware tier {candidate!r}; expected 'auto' or one of "
                    f"{sorted(profiles)}"
                )
        self._commit("core", {"hardware_tier": candidate})
        return candidate
