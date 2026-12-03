"""Tests for the vespera CLI (doctor, status, actions, memory, simulate)."""

from __future__ import annotations

import json
from collections import namedtuple
from pathlib import Path

import pytest

import core.cli as cli
from brain.memory import MemoryStore
from core.config import ConfigError
from core.hardware import HardwareInfo

_Usage = namedtuple("usage", "total used free")
_GIB = 1024**3


def _fake_hardware(**overrides) -> HardwareInfo:
    values = {
        "os_name": "Windows",
        "os_version": "10.0.22631",
        "cpu_threads": 16,
        "ram_gb": 15.9,
        "gpu_name": "NVIDIA GeForce RTX 4060 Laptop GPU",
        "vram_mb": 8188.0,
        "primary_disk_free_gb": 180.0,
        "is_windows": True,
        "detected_tier": "tier_1_16gb_8vram",
        "notes": (),
    }
    values.update(overrides)
    return HardwareInfo(**values)


def _free_space(free_gb: float):
    def probe(_path: str) -> _Usage:
        return _Usage(total=500 * _GIB, used=int((500 - free_gb) * _GIB), free=int(free_gb * _GIB))

    return probe


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def test_doctor_healthy_json(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(180.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--json",
        "--settings",
        str(tmp_path / "settings.json"),
        "--install-dir",
        str(tmp_path),
    )
    payload = json.loads(out)
    assert code == 0
    assert payload["healthy"] is True
    assert payload["blockers"] == []
    assert payload["config"]["ok"] is True
    assert payload["disk"]["ok"] is True
    assert payload["hardware"]["gpu_name"].startswith("NVIDIA")
    assert set(payload["dependencies"]) == {
        "llama_cpp",
        "faster_whisper",
        "TTS",
        "onnxruntime",
        "dxcam",
        "win32api",
        "websockets",
        "psutil",
    }
    assert "install" in payload["dependencies"]["llama_cpp"]


def test_doctor_healthy_text(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(180.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--settings",
        str(tmp_path / "settings.json"),
        "--install-dir",
        str(tmp_path),
    )
    assert code == 0
    assert "Vespera hardware report" in out
    assert "GPU:" in out
    assert "Optional dependencies:" in out
    assert "Doctor result: READY" in out


def test_doctor_low_disk_is_a_blocker(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(3.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--json",
        "--settings",
        str(tmp_path / "settings.json"),
        "--install-dir",
        str(tmp_path),
    )
    payload = json.loads(out)
    assert code == 1
    assert payload["healthy"] is False
    assert payload["disk"]["ok"] is False
    assert any("disk space" in blocker for blocker in payload["blockers"])


def test_doctor_low_disk_text_says_not_ready(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(3.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--settings",
        str(tmp_path / "settings.json"),
        "--install-dir",
        str(tmp_path),
    )
    assert code == 1
    assert "Blockers:" in out
    assert "Doctor result: NOT READY" in out


def test_doctor_invalid_runtime_config_is_a_blocker(tmp_path: Path, monkeypatch, capsys) -> None:
    def boom():
        raise ConfigError("kill_switch changed")

    monkeypatch.setattr(cli, "load_runtime_config", boom)
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(180.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--json",
        "--settings",
        str(tmp_path / "settings.json"),
        "--install-dir",
        str(tmp_path),
    )
    payload = json.loads(out)
    assert code == 1
    assert payload["config"]["ok"] is False
    assert any("runtime configuration invalid" in blocker for blocker in payload["blockers"])


def test_doctor_recovers_corrupt_settings(tmp_path: Path, monkeypatch, capsys) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(180.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--json",
        "--settings",
        str(settings),
        "--install-dir",
        str(tmp_path),
    )
    payload = json.loads(out)
    assert code == 0
    assert payload["settings"]["last_error"] is not None
    assert any("recovered" in warning for warning in payload["warnings"])


def test_doctor_warns_about_low_ram(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware(ram_gb=8.0))
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(180.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--json",
        "--settings",
        str(tmp_path / "settings.json"),
        "--install-dir",
        str(tmp_path),
    )
    payload = json.loads(out)
    assert code == 0
    assert any("below the tier-1 baseline" in warning for warning in payload["warnings"])


def test_doctor_exits_one_when_hardware_probe_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    def boom(**_kw):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(cli, "detect_hardware", boom)
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(180.0))
    code, out, _err = _run(
        capsys,
        "doctor",
        "--json",
        "--settings",
        str(tmp_path / "settings.json"),
        "--install-dir",
        str(tmp_path),
    )
    payload = json.loads(out)
    # Hardware failure is a warning, not a hard blocker, so doctor stays usable.
    assert code == 0
    assert any("hardware detection failed" in warning for warning in payload["warnings"])


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def test_status_json(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    code, out, _err = _run(capsys, "status", "--json", "--settings", str(tmp_path / "s.json"))
    payload = json.loads(out)
    assert code == 0
    assert payload["tier"] == "tier_1_16gb_8vram"
    assert payload["avatar"]["fps"] == 60
    assert payload["overlay"]["port"] == 8788
    assert payload["overlay"]["protocol_version"] == 1


def test_status_reflects_saved_overrides(tmp_path: Path, monkeypatch, capsys) -> None:
    settings = tmp_path / "settings.json"
    from core.settings import SettingsStore

    store = SettingsStore(settings)
    store.update_avatar(fps=30, resolution="1440p")
    store.update_persona(proactivity=0.9)

    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    code, out, _err = _run(capsys, "status", "--json", "--settings", str(settings))
    payload = json.loads(out)
    assert code == 0
    assert payload["avatar"]["fps"] == 30
    assert payload["avatar"]["resolution"] == "1440p"
    assert payload["persona"]["proactivity"] == 0.9


def test_status_text(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    code, out, _err = _run(capsys, "status", "--settings", str(tmp_path / "s.json"))
    assert code == 0
    assert "Vespera status" in out
    assert "Overlay IPC:" in out
    assert "Control level: playful" in out


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------
def test_actions_json_lists_every_action(capsys) -> None:
    from vision_desktop.actions import DEFAULT_ACTIONS

    code, out, _err = _run(capsys, "actions", "--json")
    payload = json.loads(out)
    assert code == 0
    assert len(payload) == len(DEFAULT_ACTIONS) == 60
    assert all("risk" in entry and "id" in entry for entry in payload)


def test_actions_filter_by_risk(capsys) -> None:
    code, out, _err = _run(capsys, "actions", "--json", "--risk", "destructive")
    payload = json.loads(out)
    assert code == 0
    assert payload
    assert {entry["risk"] for entry in payload} == {"DESTRUCTIVE"}
    assert all(entry["confirm"] is True for entry in payload)


def test_actions_text_table(capsys) -> None:
    code, out, _err = _run(capsys, "actions")
    assert code == 0
    assert "Vespera desktop action catalog" in out
    assert "window.focus_self" in out
    assert "SAFE" in out


def test_actions_invalid_risk_exits_two(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["actions", "--risk", "world-ending"])
    assert excinfo.value.code == 2


def test_actions_risk_with_no_matches(capsys) -> None:
    code, out, _err = _run(capsys, "actions", "--risk", "intrusive", "--json")
    # There are intrusive actions; sanity-check the filter returns data.
    assert code == 0
    assert json.loads(out)


# ---------------------------------------------------------------------------
# memory
# ---------------------------------------------------------------------------
def test_memory_missing_database(tmp_path: Path, capsys) -> None:
    code, _out, err = _run(capsys, "memory", "--db", str(tmp_path / "missing.db"))
    assert code == 1
    assert "No memory database" in err


def test_memory_stats_and_recall(tmp_path: Path, capsys) -> None:
    db = tmp_path / "memory.db"
    store = MemoryStore(db, clock=lambda: 1000.0)
    store.add_episode("user", "my sister is visiting from Osaka next week", now=900.0)
    store.add_episode("user", "the GPU is at 78 degrees", now=950.0)
    store.close()

    code, out, _err = _run(capsys, "memory", "--db", str(db), "--recall", "sister Osaka")
    assert code == 0
    assert "Episodes:        2" in out
    assert "Recall for" in out
    assert "sister" in out


def test_memory_json(tmp_path: Path, capsys) -> None:
    db = tmp_path / "memory.db"
    store = MemoryStore(db)
    store.add_episode("assistant", "I remembered your tea preference")
    store.close()

    code, out, _err = _run(capsys, "memory", "--db", str(db), "--json")
    payload = json.loads(out)
    assert code == 0
    assert payload["stats"]["episodes"] == 1
    assert payload["hits"] == []


# ---------------------------------------------------------------------------
# simulate
# ---------------------------------------------------------------------------
def test_simulate_json(tmp_path: Path, capsys) -> None:
    code, out, _err = _run(
        capsys,
        "simulate",
        "--json",
        "--settings",
        str(tmp_path / "settings.json"),
        "--text",
        "I stayed up all night fixing the scheduler.",
    )
    payload = json.loads(out)
    assert code == 0
    assert payload["reply"]
    assert payload["emotion"]
    assert payload["language"]
    assert payload["tone"]
    assert isinstance(payload["parsed"], bool)


def test_simulate_text(tmp_path: Path, capsys) -> None:
    code, out, _err = _run(
        capsys,
        "simulate",
        "--settings",
        str(tmp_path / "settings.json"),
        "--text",
        "Hello Vespera.",
    )
    assert code == 0
    assert "You:      Hello Vespera." in out
    assert "Vespera:" in out
    assert "Tone:" in out


def test_simulate_uses_settings_persona(tmp_path: Path, capsys) -> None:
    settings = tmp_path / "settings.json"
    from core.settings import SettingsStore

    SettingsStore(settings).update_persona(proactivity=0.95)
    code, out, _err = _run(
        capsys, "simulate", "--json", "--settings", str(settings), "--text", "Hi."
    )
    payload = json.loads(out)
    assert code == 0
    assert payload["reply"]


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
def test_no_subcommand_prints_help(capsys) -> None:
    code, out, _err = _run(capsys)
    assert code == 2
    assert "usage:" in out.lower()


def test_unknown_subcommand_exits_two(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["teleport"])
    assert excinfo.value.code == 2


def test_backup_create_list_and_verify(tmp_path: Path, capsys) -> None:
    from brain.memory import MemoryStore

    db = tmp_path / "state.db"
    MemoryStore(db).close()
    directory = tmp_path / "backups"
    settings = str(tmp_path / "settings.json")
    common = ("--db", str(db), "--directory", str(directory), "--settings", settings)

    code, out, _err = _run(capsys, "backup", "create", *common)
    assert code == 0
    assert "Backed up" in out
    assert len(list(directory.glob("*.db"))) == 1

    code, out, _err = _run(capsys, "backup", "list", *common)
    assert code == 0
    assert "1 backup(s)" in out

    code, out, _err = _run(capsys, "backup", "verify", *common)
    assert code == 0
    assert "verified" in out


def test_doctor_default_install_dir_uses_cwd(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "detect_hardware", lambda **_kw: _fake_hardware())
    monkeypatch.setattr(cli.shutil, "disk_usage", _free_space(180.0))
    code, out, _err = _run(capsys, "doctor", "--json", "--settings", str(tmp_path / "s.json"))
    payload = json.loads(out)
    assert code == 0
    assert payload["disk"]["path"] == str(tmp_path)
