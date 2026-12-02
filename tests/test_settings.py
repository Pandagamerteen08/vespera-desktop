"""Tests for the persistent settings store."""

from __future__ import annotations

import json
from dataclasses import fields, replace
from pathlib import Path

import pytest

from core.config import load_runtime_config
from core.permissions import ControlLevel, Permissions
from core.settings import SettingsError, SettingsStore


@pytest.fixture()
def runtime():
    return load_runtime_config()


@pytest.fixture()
def store(tmp_path: Path, runtime):
    return SettingsStore(tmp_path / "settings.json", base=runtime)


def test_defaults_match_runtime_config(store, runtime) -> None:
    assert store.overrides == {}
    assert store.path.exists() is False
    effective = store.to_runtime()
    assert effective.avatar == runtime.avatar
    assert effective.voice == runtime.voice
    assert effective.persona == runtime.persona
    assert effective.permissions == runtime.permissions
    assert effective.core.hardware_tier == "auto"


def test_update_avatar_persists_only_overrides(store) -> None:
    result = store.update_avatar(fps=30, resolution="1440p")
    assert result["fps"] == 30
    assert store.overrides == {"avatar": {"fps": 30, "resolution": "1440p"}}
    effective = store.to_runtime()
    assert effective.avatar.fps == 30
    assert effective.avatar.resolution == "1440p"
    assert effective.avatar.engine == "godot"
    assert store.path.exists()
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["overrides"] == {"avatar": {"fps": 30, "resolution": "1440p"}}


@pytest.mark.parametrize("fps", [45, 0, -30, "60", 60.5])
def test_invalid_fps_rejected_without_mutation(store, fps) -> None:
    with pytest.raises(SettingsError):
        store.update_avatar(fps=fps)
    assert store.overrides == {}
    assert store.to_runtime().avatar.fps == 60
    assert store.path.exists() is False


def test_unknown_avatar_key_rejected(store) -> None:
    with pytest.raises(SettingsError, match="unknown avatar setting"):
        store.update_avatar(hairstyle="twintails")
    assert store.overrides == {}


def test_avatar_engine_resolution_and_scale_validation(store) -> None:
    with pytest.raises(SettingsError, match="engine"):
        store.update_avatar(engine="unreal")
    with pytest.raises(SettingsError, match="resolution"):
        store.update_avatar(resolution="8k")
    with pytest.raises(SettingsError, match="scale"):
        store.update_avatar(scale=0.1)
    store.update_avatar(engine="Unity", resolution="720p", scale=1.25)
    effective = store.to_runtime()
    assert effective.avatar.engine == "unity"
    assert effective.avatar.resolution == "720p"
    assert effective.avatar.scale == 1.25


def test_promoting_secondary_language_drops_it_from_secondaries(store) -> None:
    result = store.update_voice(primary_language="ja")
    assert result["primary_language"] == "ja"
    assert "ja" not in result["secondary_languages"]
    assert store.to_runtime().voice.primary_language == "ja"


def test_voice_rejects_invalid_language_and_duplicates(store) -> None:
    with pytest.raises(SettingsError, match="unsupported primary_language"):
        store.update_voice(primary_language="klingon")
    with pytest.raises(SettingsError, match="duplicates"):
        store.update_voice(secondary_languages=["ja", "ja"])
    with pytest.raises(SettingsError, match="primary_language"):
        store.update_voice(primary_language="ja", secondary_languages=["ja", "en"])
    assert store.overrides == {}


def test_voice_clamps_are_validated(store) -> None:
    with pytest.raises(SettingsError, match="self_speech_gate_ms"):
        store.update_voice(self_speech_gate_ms=2000)
    with pytest.raises(SettingsError, match="vad_threshold"):
        store.update_voice(vad_threshold=2.0)
    with pytest.raises(SettingsError, match="subtitles"):
        store.update_voice(subtitles="yes")
    store.update_voice(subtitles=False, barge_in=False, self_speech_gate_ms=400)
    effective = store.to_runtime().voice
    assert effective.subtitles is False
    assert effective.barge_in is False
    assert effective.self_speech_gate_ms == 400


def test_persona_sliders_are_clamped(store) -> None:
    result = store.update_persona(tsundere=1.5, dere=-0.5, yandere=0.4, proactivity=0.9)
    assert result["tsundere"] == 1.0
    assert result["dere"] == 0.0
    assert result["yandere"] == 0.4
    assert result["proactivity"] == 0.9
    assert store.to_runtime().persona.tsundere == 1.0


def test_persona_rejects_non_numbers(store) -> None:
    with pytest.raises(SettingsError, match="must be a number"):
        store.update_persona(dere="lots")
    assert store.overrides == {}


def test_every_boolean_permission_can_be_toggled(store) -> None:
    for field in fields(Permissions):
        if field.name == "control_level":
            continue
        default = getattr(Permissions(), field.name)
        store.set_permission(field.name, not default)
        assert getattr(store.to_runtime().permissions, field.name) is (not default)
        store.set_permission(field.name, default)
        assert getattr(store.to_runtime().permissions, field.name) is default


def test_control_level_validation(store) -> None:
    store.set_permission("control_level", "assertive")
    assert store.to_runtime().permissions.control_level is ControlLevel.ASSERTIVE
    with pytest.raises(SettingsError, match="control_level"):
        store.set_permission("control_level", "godmode")
    assert store.to_runtime().permissions.control_level is ControlLevel.ASSERTIVE


def test_unknown_permission_rejected(store) -> None:
    with pytest.raises(SettingsError, match="unknown permission"):
        store.set_permission("allow_world_domination", True)
    assert store.overrides == {}


def test_update_permissions_is_atomic(store) -> None:
    with pytest.raises(SettingsError):
        store.update_permissions(screen_vision=False, allow_typing="yes")
    assert store.overrides == {}
    assert store.to_runtime().permissions.screen_vision is True
    result = store.update_permissions(screen_vision=False, allow_typing=True)
    assert result["screen_vision"] is False
    assert result["allow_typing"] is True


def test_set_tier_validates_against_profiles(store) -> None:
    assert store.set_tier("tier_2_32gb_8vram") == "tier_2_32gb_8vram"
    assert store.to_runtime().core.hardware_tier == "tier_2_32gb_8vram"
    assert store.set_tier("auto") == "auto"
    with pytest.raises(SettingsError, match="unknown hardware tier"):
        store.set_tier("tier_99")
    assert store.to_runtime().core.hardware_tier == "auto"


def test_overrides_survive_new_defaults(tmp_path: Path) -> None:
    base = load_runtime_config()
    path = tmp_path / "settings.json"
    first = SettingsStore(path, base=base)
    first.update_avatar(fps=30)
    first.update_persona(proactivity=0.8)

    upgraded_defaults = replace(
        base,
        avatar=replace(base.avatar, name="Vespera Mk II", fps=120),
        persona=replace(base.persona, proactivity=0.2),
    )
    reopened = SettingsStore(path, base=upgraded_defaults)
    effective = reopened.to_runtime()
    assert effective.avatar.fps == 30  # user override wins
    assert effective.avatar.name == "Vespera Mk II"  # untouched default survives
    assert effective.persona.proactivity == 0.8


def test_corrupt_json_is_quarantined(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("this is not json", encoding="utf-8")
    store = SettingsStore(path, base=load_runtime_config())
    assert store.overrides == {}
    assert store.last_error is not None
    assert store.corrupt_backup is not None
    assert store.corrupt_backup.exists()
    assert not path.exists()
    assert store.to_runtime().avatar.fps == 60


def test_unknown_section_is_quarantined(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"schema_version": 1, "overrides": {"plugins": {"evil": True}}}),
        encoding="utf-8",
    )
    store = SettingsStore(path, base=load_runtime_config())
    assert store.last_error is not None
    assert store.corrupt_backup is not None
    assert "unknown settings section" in store.last_error


def test_save_is_atomic_and_leaves_no_temp_files(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json", base=load_runtime_config())
    store.update_avatar(fps=120)
    assert list(tmp_path.glob(".vespera-settings-*")) == []
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    assert payload["overrides"]["avatar"]["fps"] == 120
    assert payload["updated_at"] >= 0


def test_subscribers_receive_changes_and_can_unsubscribe(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json", base=load_runtime_config())
    seen: list[tuple[str, dict[str, object]]] = []
    unsubscribe = store.subscribe(lambda section, changes: seen.append((section, dict(changes))))
    store.update_avatar(fps=30)
    assert seen == [("avatar", {"fps": 30})]
    unsubscribe()
    store.update_avatar(fps=60)
    assert len(seen) == 1


def test_failing_subscriber_does_not_break_settings(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json", base=load_runtime_config())
    seen: list[str] = []

    def broken(_section, _changes) -> None:
        raise RuntimeError("subscriber bug")

    store.subscribe(broken)
    store.subscribe(lambda section, _changes: seen.append(section))
    store.update_avatar(fps=30)
    assert seen == ["avatar"]
    assert store.to_runtime().avatar.fps == 30


def test_reset_clears_overrides_and_file(store) -> None:
    store.update_avatar(fps=30)
    store.set_permission("allow_typing", True)
    assert store.path.exists()
    result = store.reset()
    assert result["overrides"] == {}
    assert store.overrides == {}
    assert store.path.exists() is False
    assert store.to_runtime().avatar.fps == 60


def test_idempotent_load(store) -> None:
    assert store.load() is store
    assert store.load() is store


def test_snapshot_and_menu_state_are_json_safe(store) -> None:
    store.update_avatar(fps=120)
    store.set_permission("control_level", "full")
    snapshot = store.snapshot()
    json.dumps(snapshot)
    assert snapshot["avatar"]["fps"] == 120
    assert snapshot["permissions"]["control_level"] == "full"
    menu = store.as_menu_state()
    json.dumps(menu)
    assert menu["fps"] == 120
    assert menu["tier"] == "auto"
    assert menu["kill_switch"] == "Ctrl+Alt+Shift+Backspace"


def test_no_op_update_does_not_touch_disk(store) -> None:
    store.update_avatar()
    assert store.overrides == {}
    assert store.path.exists() is False
