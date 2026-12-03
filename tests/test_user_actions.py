"""Tests for the declarative user-action loader."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core.permissions import RiskLevel
from core.user_actions import (
    MAX_USER_ACTIONS,
    UserActionError,
    UserActionSpec,
    load_user_actions,
    register_user_actions,
    to_desktop_action,
)
from vision_desktop.actions import CAPABILITIES, ActionCategory, ActionRegistry


def _write(tmp_path: Path, payload: Any) -> Path:
    path = tmp_path / "user_actions.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _action(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": "open-notes",
        "label": "Open my notes",
        "command": ["notepad.exe", "C:\\Users\\me\\notes.md"],
    }
    entry.update(overrides)
    return entry


def _file(*entries: dict[str, Any], version: Any = 1) -> dict[str, Any]:
    return {"version": version, "actions": list(entries)}


def test_loads_a_valid_file(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(risk="safe", requires=["app_launch"])))
    specs = load_user_actions(path)
    assert len(specs) == 1
    spec = specs[0]
    assert isinstance(spec, UserActionSpec)
    assert spec.id == "open-notes"
    assert spec.action_id == "user.open-notes"
    assert spec.command == ("notepad.exe", "C:\\Users\\me\\notes.md")
    assert spec.requires == ("app_launch",)
    assert spec.risk == "safe"


def test_missing_file_is_not_an_error(tmp_path: Path) -> None:
    assert load_user_actions(tmp_path / "absent.json") == ()


def test_directory_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UserActionError, match="directory"):
        load_user_actions(tmp_path)


def test_malformed_json(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(UserActionError, match="not valid JSON"):
        load_user_actions(path)


def test_wrong_version(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(), version=2))
    with pytest.raises(UserActionError, match="version must be 1"):
        load_user_actions(path)


def test_missing_version(tmp_path: Path) -> None:
    path = _write(tmp_path, {"actions": [_action()]})
    with pytest.raises(UserActionError, match="version"):
        load_user_actions(path)


def test_unknown_top_level_key(tmp_path: Path) -> None:
    path = _write(tmp_path, {"version": 1, "actions": [], "extras": 1})
    with pytest.raises(UserActionError, match="unknown key"):
        load_user_actions(path)


def test_unknown_action_key(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(shell=True)))
    with pytest.raises(UserActionError, match="unknown key"):
        load_user_actions(path)


def test_empty_actions_list(tmp_path: Path) -> None:
    assert load_user_actions(_write(tmp_path, _file())) == ()


@pytest.mark.parametrize("bad_id", ["A", "Open-Notes", "open notes", "-leading", "x", "a" * 41])
def test_bad_ids(tmp_path: Path, bad_id: str) -> None:
    path = _write(tmp_path, _file(_action(id=bad_id)))
    with pytest.raises(UserActionError, match=r"id must match"):
        load_user_actions(path)


def test_uppercase_ids_are_rejected_so_case_collisions_cannot_exist(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(id="Notes"), _action(id="notes")))
    with pytest.raises(UserActionError, match=r"id must match"):
        load_user_actions(path)


def test_duplicate_id(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(), _action()))
    with pytest.raises(UserActionError, match="duplicate action id"):
        load_user_actions(path)


def test_empty_command(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(command=[])))
    with pytest.raises(UserActionError, match="non-empty list"):
        load_user_actions(path)


def test_command_must_be_a_list(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(command="notepad.exe")))
    with pytest.raises(UserActionError, match="non-empty list"):
        load_user_actions(path)


def test_non_string_argument(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(command=["notepad.exe", 3])))
    with pytest.raises(UserActionError, match=r"command\[1\] must be a string"):
        load_user_actions(path)


def test_blank_argument(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(command=["notepad.exe", "  "])))
    with pytest.raises(UserActionError, match="is empty"):
        load_user_actions(path)


@pytest.mark.parametrize("metacharacter", [";", "|", "&", ">", "<", "`", "$", "(", ")", "\n"])
def test_shell_metacharacters_are_rejected(tmp_path: Path, metacharacter: str) -> None:
    path = _write(tmp_path, _file(_action(command=["cmd.exe", f"/c calc{metacharacter}rm"])))
    with pytest.raises(UserActionError, match="shell metacharacter"):
        load_user_actions(path)


def test_arguments_with_spaces_are_fine(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        _file(_action(command=["C:\\Program Files\\App\\app.exe", "--title", "my notes"])),
    )
    assert load_user_actions(path)[0].command[0] == "C:\\Program Files\\App\\app.exe"


def test_destructive_without_gate(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(risk="destructive")))
    with pytest.raises(UserActionError, match="needs allow_destructive=true and confirm=true"):
        load_user_actions(path)


def test_destructive_without_confirmation(tmp_path: Path) -> None:
    path = _write(
        tmp_path, _file(_action(risk="destructive", allow_destructive=True, confirm=False))
    )
    with pytest.raises(UserActionError, match="needs allow_destructive=true and confirm=true"):
        load_user_actions(path)


def test_destructive_with_the_gate(tmp_path: Path) -> None:
    path = _write(
        tmp_path, _file(_action(risk="destructive", allow_destructive=True, confirm=True))
    )
    spec = load_user_actions(path)[0]
    assert spec.risk == "destructive"
    assert spec.allow_destructive is True


def test_bad_risk(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(risk="apocalyptic")))
    with pytest.raises(UserActionError, match="safe\\|playful"):
        load_user_actions(path)


def test_unknown_capability(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(requires=["mind_control"])))
    with pytest.raises(UserActionError, match="unknown capabilit"):
        load_user_actions(path)


def test_known_capabilities_are_accepted(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(requires=sorted(CAPABILITIES))))
    assert set(load_user_actions(path)[0].requires) == set(CAPABILITIES)


def test_too_many_actions(tmp_path: Path) -> None:
    entries = [_action(id=f"action-{index}") for index in range(MAX_USER_ACTIONS + 1)]
    path = _write(tmp_path, _file(*entries))
    with pytest.raises(UserActionError, match="the limit is 32"):
        load_user_actions(path)


def test_defaults_are_conservative(tmp_path: Path) -> None:
    spec = load_user_actions(_write(tmp_path, _file(_action())))[0]
    assert spec.risk == "intrusive"
    assert spec.confirm is True
    assert spec.reversible is True
    assert spec.allow_destructive is False
    assert spec.category == "app"
    assert spec.requires == ()


def test_bad_category(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(category="hacking")))
    with pytest.raises(UserActionError, match="category"):
        load_user_actions(path)


def test_to_desktop_action_mapping(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        _file(
            _action(
                risk="playful",
                category="media",
                requires=["media"],
                description="starts the focus playlist",
                confirm=False,
            )
        ),
    )
    action = to_desktop_action(load_user_actions(path)[0])
    assert action.id == "user.open-notes"
    assert action.risk is RiskLevel.PLAYFUL
    assert action.category is ActionCategory.MEDIA
    assert action.requires == ("media",)
    assert action.confirm is False
    assert action.reversible is True
    assert action.description == "starts the focus playlist"
    assert action.as_dict()["id"] == "user.open-notes"


def test_default_description_is_generated(tmp_path: Path) -> None:
    action = to_desktop_action(load_user_actions(_write(tmp_path, _file(_action())))[0])
    assert action.description


def test_payload_is_json_safe(tmp_path: Path) -> None:
    spec = load_user_actions(_write(tmp_path, _file(_action(requires=["app_launch"]))))[0]
    payload = spec.as_payload()
    assert payload["action_id"] == "user.open-notes"
    assert payload["risk"] == "INTRUSIVE"
    assert json.loads(json.dumps(payload)) == payload


def test_registration_count(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(), _action(id="second-one", label="Second")))
    registry = ActionRegistry([])
    assert register_user_actions(registry, path) == 2
    assert "user.open-notes" in registry
    assert "user.second-one" in registry
    assert len(registry) == 2


def test_validation_happens_before_registration(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action(), _action(id="broken", command=[])))
    registry = ActionRegistry([])
    with pytest.raises(UserActionError):
        register_user_actions(registry, path)
    assert len(registry) == 0


def test_registration_rejects_an_existing_id(tmp_path: Path) -> None:
    path = _write(tmp_path, _file(_action()))
    registry = ActionRegistry([])
    register_user_actions(registry, path)
    with pytest.raises(UserActionError, match="already registered"):
        register_user_actions(registry, path)
    assert len(registry) == 1


def test_registered_action_survives_the_registry_gate() -> None:
    registry = ActionRegistry([])
    spec = UserActionSpec(
        id="demo",
        label="Demo",
        command=("notepad.exe",),
        risk="safe",
        requires=("app_launch",),
    )
    registry.register(to_desktop_action(spec))
    assert registry.get("user.demo").risk is RiskLevel.SAFE
    assert registry.to_catalog()[0]["id"] == "user.demo"
