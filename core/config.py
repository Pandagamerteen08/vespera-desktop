"""Typed access to Vespera's hardware profiles and user runtime configuration.

Two sources of truth:

* ``config/hardware_profiles.json`` — budgets, model choices and render policy
  per scalability tier. Read-only for the application; edited by maintainers.
* ``config/vespera.default.toml`` — user-editable runtime settings. The
  right-click menu writes changes back through the settings service, which
  re-validates them with this module.

Nothing here imports a third-party package, so profile loading works during
installer preflight before the virtual environment exists.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from core.permissions import Permissions

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILES_PATH = PACKAGE_ROOT / "config" / "hardware_profiles.json"
DEFAULT_RUNTIME_PATH = PACKAGE_ROOT / "config" / "vespera.default.toml"

SUPPORTED_LANGUAGES: frozenset[str] = frozenset(
    {"en", "ja", "zh", "es", "ko", "fr", "de", "pt", "ru", "it"}
)
SUPPORTED_RESOLUTIONS: frozenset[str] = frozenset({"720p", "1080p", "1440p", "4k"})
SUPPORTED_FPS: frozenset[int] = frozenset({30, 60, 120})
SUPPORTED_ENGINES: frozenset[str] = frozenset({"godot", "unity", "native"})


class ConfigError(ValueError):
    """Raised when a configuration file is missing, malformed or inconsistent."""


# ---------------------------------------------------------------------------
# Hardware profiles
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class DiskPolicy:
    primary_root: str
    install_dir: str
    data_dir: str
    min_free_gb: float
    cold_storage_letters: tuple[str, ...] = ()

    def has_safety_headroom(self, free_gb: float) -> bool:
        return free_gb >= self.min_free_gb


@dataclass(frozen=True, slots=True)
class RenderPolicy:
    default_resolution: str
    resolution_options: tuple[str, ...]
    default_fps: int
    fps_options: tuple[int, ...]
    downshift_fps: int
    always_on_top: bool = True
    click_through_alpha: bool = True

    def clamp_fps(self, fps: int) -> int:
        """Return the closest allowed frame cap for ``fps``."""

        return min(self.fps_options, key=lambda option: abs(option - fps))


@dataclass(frozen=True, slots=True)
class ModelConfig:
    role: str
    name: str
    file: str
    runtime: str
    quant: str | None
    vram_mb: tuple[int, int]
    context: int | None = None
    kv_cache: str | None = None
    source: str | None = None
    sha256: str | None = None
    time_sliced: bool = False

    @property
    def min_vram_mb(self) -> int:
        return self.vram_mb[0]

    @property
    def max_vram_mb(self) -> int:
        return self.vram_mb[1]


@dataclass(frozen=True, slots=True)
class HardwareProfile:
    tier: str
    label: str
    requires_system_ram_gb: int
    requires_vram_mb: int
    system_ram_gb: int
    vram_total_mb: int
    vram_ceiling_mb: int
    ddr5_model_pool_mb: int
    disk: DiskPolicy
    render: RenderPolicy
    models: Mapping[str, ModelConfig] = field(default_factory=dict)
    residency_mb: Mapping[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def vram_headroom_mb(self) -> int:
        return self.vram_total_mb - self.vram_ceiling_mb

    def model(self, role: str) -> ModelConfig:
        try:
            return self.models[role]
        except KeyError as exc:
            raise ConfigError(f"profile {self.tier!r} has no model for role {role!r}") from exc

    def residency(self, subsystem: str) -> tuple[int, int]:
        return self.residency_mb.get(subsystem, (0, 0))

    def supports(self, *, system_ram_gb: float, vram_mb: float) -> bool:
        return system_ram_gb >= self.requires_system_ram_gb and vram_mb >= self.requires_vram_mb


def _require(mapping: Mapping[str, Any], key: str, ctx: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"{ctx}: missing required key {key!r}")
    return mapping[key]


def _as_tuple_int(pair: Any, ctx: str) -> tuple[int, int]:
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise ConfigError(f"{ctx}: expected a two-element [min, max] list, got {pair!r}")
    low, high = int(pair[0]), int(pair[1])
    if low > high:
        raise ConfigError(f"{ctx}: vram range min {low} exceeds max {high}")
    return low, high


def _parse_model(role: str, raw: Mapping[str, Any]) -> ModelConfig:
    ctx = f"model {role!r}"
    return ModelConfig(
        role=role,
        name=str(_require(raw, "name", ctx)),
        file=str(_require(raw, "file", ctx)),
        runtime=str(_require(raw, "runtime", ctx)),
        quant=(str(raw["quant"]) if raw.get("quant") is not None else None),
        vram_mb=_as_tuple_int(_require(raw, "vram_mb", ctx), ctx),
        context=int(raw["context"]) if raw.get("context") is not None else None,
        kv_cache=(str(raw["kv_cache"]) if raw.get("kv_cache") is not None else None),
        source=(str(raw["source"]) if raw.get("source") is not None else None),
        sha256=(str(raw["sha256"]) if raw.get("sha256") is not None else None),
        time_sliced=bool(raw.get("time_sliced", False)),
    )


def _parse_profile(tier: str, raw: Mapping[str, Any]) -> HardwareProfile:
    ctx = f"profile {tier!r}"
    requires = _require(raw, "requires", ctx)
    disk_raw = _require(raw, "disk", ctx)
    render_raw = _require(raw, "render", ctx)
    models_raw = _require(raw, "models", ctx)
    residency_raw = raw.get("residency_mb", {})

    render = RenderPolicy(
        default_resolution=str(_require(render_raw, "default_resolution", f"{ctx}.render")),
        resolution_options=tuple(
            str(item) for item in _require(render_raw, "resolution_options", f"{ctx}.render")
        ),
        default_fps=int(_require(render_raw, "default_fps", f"{ctx}.render")),
        fps_options=tuple(
            int(item) for item in _require(render_raw, "fps_options", f"{ctx}.render")
        ),
        downshift_fps=int(_require(render_raw, "downshift_fps", f"{ctx}.render")),
        always_on_top=bool(render_raw.get("always_on_top", True)),
        click_through_alpha=bool(render_raw.get("click_through_alpha", True)),
    )
    if render.default_resolution not in render.resolution_options:
        raise ConfigError(
            f"{ctx}: default_resolution {render.default_resolution!r} is not in resolution_options"
        )
    if render.default_fps not in render.fps_options:
        raise ConfigError(f"{ctx}: default_fps {render.default_fps} is not in fps_options")

    disk = DiskPolicy(
        primary_root=str(_require(disk_raw, "primary_root", f"{ctx}.disk")),
        install_dir=str(_require(disk_raw, "install_dir", f"{ctx}.disk")),
        data_dir=str(_require(disk_raw, "data_dir", f"{ctx}.disk")),
        min_free_gb=float(disk_raw.get("min_free_gb", 25)),
        cold_storage_letters=tuple(
            str(item) for item in disk_raw.get("cold_storage_letters", ())
        ),
    )

    profile = HardwareProfile(
        tier=tier,
        label=str(raw.get("label", tier)),
        requires_system_ram_gb=int(requires.get("system_ram_gb", 0)),
        requires_vram_mb=int(requires.get("vram_mb", 0)),
        system_ram_gb=int(_require(raw, "system_ram_gb", ctx)),
        vram_total_mb=int(_require(raw, "vram_total_mb", ctx)),
        vram_ceiling_mb=int(_require(raw, "vram_ceiling_mb", ctx)),
        ddr5_model_pool_mb=int(raw.get("ddr5_model_pool_mb", 0)),
        disk=disk,
        render=render,
        models={role: _parse_model(role, spec) for role, spec in models_raw.items()},
        residency_mb={
            name: _as_tuple_int(bounds, f"{ctx}.residency_mb.{name}")
            for name, bounds in residency_raw.items()
        },
    )
    if profile.vram_ceiling_mb > profile.vram_total_mb:
        raise ConfigError(
            f"{ctx}: vram_ceiling_mb {profile.vram_ceiling_mb} exceeds "
            f"vram_total_mb {profile.vram_total_mb}"
        )
    return profile


def load_profiles(path: str | Path | None = None) -> dict[str, HardwareProfile]:
    """Load and validate every hardware profile."""

    target = Path(path) if path is not None else DEFAULT_PROFILES_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"hardware profiles not found: {target}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"hardware profiles are not valid JSON ({target}): {exc}") from exc

    profiles_raw = raw.get("profiles")
    if not isinstance(profiles_raw, dict) or not profiles_raw:
        raise ConfigError(f"{target}: expected a non-empty 'profiles' object")
    return {tier: _parse_profile(tier, spec) for tier, spec in profiles_raw.items()}


def load_profile(tier: str, path: str | Path | None = None) -> HardwareProfile:
    profiles = load_profiles(path)
    try:
        return profiles[tier]
    except KeyError as exc:
        raise ConfigError(
            f"unknown hardware tier {tier!r}; expected one of {sorted(profiles)}"
        ) from exc


def detect_tier(
    *,
    system_ram_gb: float,
    vram_mb: float,
    profiles: Mapping[str, HardwareProfile] | None = None,
) -> str:
    """Pick the richest tier the host actually satisfies.

    Falls back to the smallest tier so a below-spec machine still starts with
    conservative budgets instead of refusing to launch.
    """

    available = profiles or load_profiles()
    ordered = sorted(
        available.values(),
        key=lambda profile: (profile.requires_system_ram_gb, profile.requires_vram_mb),
    )
    fallback = ordered[0].tier
    chosen = fallback
    for profile in ordered:
        if profile.supports(system_ram_gb=system_ram_gb, vram_mb=vram_mb):
            chosen = profile.tier
    return chosen


# ---------------------------------------------------------------------------
# Runtime configuration (user-editable TOML)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CoreConfig:
    hardware_tier: str = "auto"
    log_level: str = "INFO"
    json_logs: bool = True
    data_dir: str = "var"
    heartbeat_interval_ms: int = 500
    time_sliced_vision: bool = True


@dataclass(frozen=True, slots=True)
class AvatarConfig:
    name: str = "Vespera"
    model_path: str = "assets/models/vespera.vrm"
    engine: str = "godot"
    resolution: str = "1080p"
    fps: int = 60
    scale: float = 1.0
    always_on_top: bool = True
    click_through: bool = True
    idle_motion: bool = True


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    stt_model: str = "faster-whisper-small"
    tts_engine: str = "xtts-v2"
    primary_language: str = "en"
    secondary_languages: tuple[str, ...] = ("ja", "zh", "es")
    subtitles: bool = True
    barge_in: bool = True
    self_speech_gate_ms: int = 220
    vad_threshold: float = 0.5


@dataclass(frozen=True, slots=True)
class PersonaConfig:
    tsundere: float = 0.55
    dere: float = 0.45
    yandere: float = 0.25
    proactivity: float = 0.55


@dataclass(frozen=True, slots=True)
class SafetyConfig:
    kill_switch: str = "Ctrl+Alt+Shift+Backspace"
    auto_restart: bool = True
    crash_restart_delay_ms: int = 1000


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    core: CoreConfig = field(default_factory=CoreConfig)
    avatar: AvatarConfig = field(default_factory=AvatarConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    persona: PersonaConfig = field(default_factory=PersonaConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    permissions: Permissions = field(default_factory=lambda: _default_permissions())
    source_path: Path | None = None

    def with_permissions(self, **changes: Any) -> RuntimeConfig:
        return replace(self, permissions=replace(self.permissions, **changes))


def _default_permissions() -> Permissions:
    return Permissions()


def _section(raw: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"configuration section [{name}] must be a table")
    return value


def _get_bool(section: Mapping[str, Any], key: str, default: bool, ctx: str) -> bool:
    value = section.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{ctx}.{key} must be true or false, got {value!r}")
    return value


def _get_int(section: Mapping[str, Any], key: str, default: int, ctx: str) -> int:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{ctx}.{key} must be an integer, got {value!r}")
    return value


def _get_float(section: Mapping[str, Any], key: str, default: float, ctx: str) -> float:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{ctx}.{key} must be a number, got {value!r}")
    return float(value)


def _get_str(section: Mapping[str, Any], key: str, default: str, ctx: str) -> str:
    value = section.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{ctx}.{key} must be a string, got {value!r}")
    return value


def _unit(section: Mapping[str, Any], key: str, ctx: str) -> float:
    value = _get_float(section, key, 0.5, ctx)
    if not 0.0 <= value <= 1.0:
        raise ConfigError(f"{ctx}.{key} must be between 0 and 1, got {value}")
    return value


def load_runtime_config(path: str | Path | None = None) -> RuntimeConfig:
    """Load, validate and materialise ``vespera.default.toml``.

    Missing keys fall back to the dataclass defaults, so old configuration files
    keep working after an upgrade adds a setting.
    """

    target = Path(path) if path is not None else DEFAULT_RUNTIME_PATH
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"runtime configuration not found: {target}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"runtime configuration is not valid TOML ({target}): {exc}") from exc

    core_raw = _section(raw, "core")
    avatar_raw = _section(raw, "avatar")
    voice_raw = _section(raw, "voice")
    persona_raw = _section(raw, "persona")
    safety_raw = _section(raw, "safety")

    core = CoreConfig(
        hardware_tier=_get_str(core_raw, "hardware_tier", "auto", "core"),
        log_level=_get_str(core_raw, "log_level", "INFO", "core").upper(),
        json_logs=_get_bool(core_raw, "json_logs", True, "core"),
        data_dir=_get_str(core_raw, "data_dir", "var", "core"),
        heartbeat_interval_ms=_get_int(core_raw, "heartbeat_interval_ms", 500, "core"),
        time_sliced_vision=_get_bool(core_raw, "time_sliced_vision", True, "core"),
    )
    if core.heartbeat_interval_ms != 500:
        raise ConfigError(
            "core.heartbeat_interval_ms must stay at 500 ms; the watchdog service "
            "and named-pipe protocol depend on this cadence"
        )

    avatar = AvatarConfig(
        name=_get_str(avatar_raw, "name", "Vespera", "avatar"),
        model_path=_get_str(avatar_raw, "model_path", "assets/models/vespera.vrm", "avatar"),
        engine=_get_str(avatar_raw, "engine", "godot", "avatar").lower(),
        resolution=_get_str(avatar_raw, "resolution", "1080p", "avatar").lower(),
        fps=_get_int(avatar_raw, "fps", 60, "avatar"),
        scale=_get_float(avatar_raw, "scale", 1.0, "avatar"),
        always_on_top=_get_bool(avatar_raw, "always_on_top", True, "avatar"),
        click_through=_get_bool(avatar_raw, "click_through", True, "avatar"),
        idle_motion=_get_bool(avatar_raw, "idle_motion", True, "avatar"),
    )
    if avatar.engine not in SUPPORTED_ENGINES:
        raise ConfigError(
            f"avatar.engine must be one of {sorted(SUPPORTED_ENGINES)}, got {avatar.engine!r}"
        )
    if avatar.resolution not in SUPPORTED_RESOLUTIONS:
        raise ConfigError(
            f"avatar.resolution must be one of {sorted(SUPPORTED_RESOLUTIONS)}, "
            f"got {avatar.resolution!r}"
        )
    if avatar.fps not in SUPPORTED_FPS:
        raise ConfigError(f"avatar.fps must be one of {sorted(SUPPORTED_FPS)}, got {avatar.fps}")
    if not 0.25 <= avatar.scale <= 3.0:
        raise ConfigError(f"avatar.scale must be between 0.25 and 3.0, got {avatar.scale}")

    primary_language = _get_str(voice_raw, "primary_language", "en", "voice")
    secondary_raw = voice_raw.get("secondary_languages", ["ja", "zh", "es"])
    if not isinstance(secondary_raw, list) or not all(isinstance(x, str) for x in secondary_raw):
        raise ConfigError("voice.secondary_languages must be a list of language codes")
    languages = tuple(code.lower() for code in secondary_raw)
    for code in (primary_language, *languages):
        if code.lower() not in SUPPORTED_LANGUAGES:
            raise ConfigError(
                f"unsupported language code {code!r}; supported: {sorted(SUPPORTED_LANGUAGES)}"
            )
    if not 0.0 <= _get_float(voice_raw, "vad_threshold", 0.5, "voice") <= 1.0:
        raise ConfigError("voice.vad_threshold must be between 0 and 1")

    voice = VoiceConfig(
        stt_model=_get_str(voice_raw, "stt_model", "faster-whisper-small", "voice"),
        tts_engine=_get_str(voice_raw, "tts_engine", "xtts-v2", "voice"),
        primary_language=primary_language.lower(),
        secondary_languages=tuple(code for code in languages if code != primary_language.lower()),
        subtitles=_get_bool(voice_raw, "subtitles", True, "voice"),
        barge_in=_get_bool(voice_raw, "barge_in", True, "voice"),
        self_speech_gate_ms=_get_int(voice_raw, "self_speech_gate_ms", 220, "voice"),
        vad_threshold=_get_float(voice_raw, "vad_threshold", 0.5, "voice"),
    )
    if not 0 <= voice.self_speech_gate_ms <= 1500:
        raise ConfigError("voice.self_speech_gate_ms must be between 0 and 1500")

    persona = PersonaConfig(
        tsundere=_unit(persona_raw, "tsundere", "persona"),
        dere=_unit(persona_raw, "dere", "persona"),
        yandere=_unit(persona_raw, "yandere", "persona"),
        proactivity=_unit(persona_raw, "proactivity", "persona"),
    )

    safety = SafetyConfig(
        kill_switch=_get_str(safety_raw, "kill_switch", "Ctrl+Alt+Shift+Backspace", "safety"),
        auto_restart=_get_bool(safety_raw, "auto_restart", True, "safety"),
        crash_restart_delay_ms=_get_int(safety_raw, "crash_restart_delay_ms", 1000, "safety"),
    )
    if safety.kill_switch != "Ctrl+Alt+Shift+Backspace":
        raise ConfigError(
            "safety.kill_switch is fixed to Ctrl+Alt+Shift+Backspace; the watchdog and "
            "instructions manual reference this exact chord"
        )
    if safety.crash_restart_delay_ms < 250:
        raise ConfigError("safety.crash_restart_delay_ms must be >= 250 to avoid restart storms")

    return RuntimeConfig(
        core=core,
        avatar=avatar,
        voice=voice,
        persona=persona,
        safety=safety,
        permissions=_load_permissions(raw),
        source_path=target,
    )


def _load_permissions(raw: Mapping[str, Any]) -> Permissions:
    section = _section(raw, "permissions")
    defaults = Permissions()
    kwargs: dict[str, Any] = {}
    for key in ("screen_vision", "media_control", "pause_music", "desktop_antics"):
        kwargs[key] = _get_bool(section, key, getattr(defaults, key), "permissions")
    for key in (
        "allow_app_launch",
        "allow_window_management",
        "allow_typing",
        "allow_process_termination",
        "allow_close_blocking",
        "allow_cursor_antics",
    ):
        kwargs[key] = _get_bool(section, key, getattr(defaults, key), "permissions")
    kwargs["control_level"] = _get_str(
        section, "control_level", str(defaults.control_level), "permissions"
    ).lower()
    try:
        return Permissions(**kwargs)
    except ValueError as exc:
        raise ConfigError(f"permissions.control_level invalid: {exc}") from exc
