"""Tests for the watchdog, persistence and packaging layer.

These run on Linux and Windows: only pure policy, framing and declarative
artefacts are exercised. Service creation, powercfg and Inno Setup require a
real Windows 11 host.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from watchdog import service
from watchdog.heartbeat import (
    BEAT_INTERVAL_S,
    MAX_FRAME_BYTES,
    Heartbeat,
    HeartbeatMonitor,
    NamedPipeClient,
    NamedPipeServer,
    decode_beat,
    encode_beat,
)

ROOT = Path(__file__).resolve().parents[1]
TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
TRIGGER_TAGS = {
    "vespera_startup.xml": "BootTrigger",
    "vespera_logon.xml": "LogonTrigger",
    "vespera_unlock.xml": "SessionStateChangeTrigger",
    "vespera_resume.xml": "EventTrigger",
}


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


# ---------------------------------------------------------------------------
# Heartbeat framing
# ---------------------------------------------------------------------------
def test_beat_framing_round_trip() -> None:
    beat = Heartbeat(source="core", seq=7, pid=4242, detail={"vram_mb": 7350})
    frame = encode_beat(beat)
    assert frame.endswith(b"\n")
    assert len(frame) <= MAX_FRAME_BYTES + 1
    decoded = decode_beat(frame)
    assert decoded == beat


def test_decode_accepts_text_frames() -> None:
    frame = encode_beat(Heartbeat(source="overlay", seq=1)).decode("ascii").strip()
    assert decode_beat(frame).source == "overlay"


@pytest.mark.parametrize(
    "frame",
    [
        b"",
        b"\n",
        b"not-json\n",
        b'{"v":1,"seq":1}\n',
        b'{"v":1,"source":"core"}\n',
        b'{"v":99,"source":"core","seq":1}\n',
        b'{"v":1,"source":"core","seq":-1}\n',
        b'{"v":1,"source":"core","seq":1,"state":"zombie"}\n',
        b'{"v":1,"source":"core","seq":1,"ts":"now"}\n',
    ],
)
def test_decode_rejects_malformed_frames(frame: bytes) -> None:
    with pytest.raises(ValueError):
        decode_beat(frame)


def test_encode_rejects_oversized_frame() -> None:
    beat = Heartbeat(source="core", seq=1, detail={"blob": "x" * (MAX_FRAME_BYTES + 10)})
    with pytest.raises(ValueError):
        encode_beat(beat)


def test_beat_interval_is_500ms() -> None:
    assert BEAT_INTERVAL_S == 0.5


# ---------------------------------------------------------------------------
# Heartbeat monitoring
# ---------------------------------------------------------------------------
def test_monitor_trips_after_three_missed_beats() -> None:
    clock = FakeClock()
    monitor = HeartbeatMonitor(clock=clock)
    monitor.beat("core", seq=1)
    clock.advance(1.4)
    assert monitor.poll() == ()
    clock.advance(0.2)  # 1.6 s total, beyond 0.5 s * 3
    lost = monitor.poll()
    assert len(lost) == 1
    assert lost[0].source == "core"
    assert lost[0].missed_beats >= 3
    assert lost[0].last_seq == 1


def test_lost_is_reported_only_once_per_outage() -> None:
    clock = FakeClock()
    monitor = HeartbeatMonitor(clock=clock)
    monitor.beat("core", seq=1)
    clock.advance(2.0)
    assert len(monitor.poll()) == 1
    clock.advance(5.0)
    assert monitor.poll() == ()
    assert monitor.lost_events == 1
    assert monitor.status()["core"].tripped is True


def test_recovery_rearms_the_monitor() -> None:
    clock = FakeClock()
    monitor = HeartbeatMonitor(clock=clock)
    monitor.beat("core", seq=1)
    clock.advance(2.0)
    assert len(monitor.poll()) == 1

    result = monitor.beat("core", seq=2)
    assert result.recovered is True
    assert result.accepted is True
    status = monitor.status()
    assert status["core"].alive is True
    assert status["core"].tripped is False

    clock.advance(2.0)
    lost = monitor.poll()
    assert len(lost) == 1
    assert monitor.lost_events == 2


def test_duplicate_sequence_is_rejected_but_still_alive() -> None:
    clock = FakeClock()
    monitor = HeartbeatMonitor(clock=clock)
    monitor.beat("core", seq=5)
    duplicate = monitor.beat("core", seq=5)
    assert duplicate.accepted is False
    assert monitor.status()["core"].beats == 1
    assert monitor.status()["core"].alive is True


def test_multiple_sources_are_independent() -> None:
    clock = FakeClock()
    monitor = HeartbeatMonitor(clock=clock)
    monitor.beat("core", seq=1)
    monitor.beat("overlay", seq=1)
    clock.advance(1.0)
    monitor.beat("core", seq=2)
    clock.advance(0.6)
    lost = monitor.poll()
    assert [item.source for item in lost] == ["overlay"]
    status = monitor.status()
    assert status["core"].alive is True
    assert status["overlay"].alive is False


def test_status_includes_registered_source_before_first_beat() -> None:
    clock = FakeClock()
    monitor = HeartbeatMonitor(clock=clock)
    monitor.register("core")
    status = monitor.status()
    assert status["core"].alive is True
    assert status["core"].beats == 0
    clock.advance(1.6)
    assert monitor.poll()[0].source == "core"


def test_async_run_loop_detects_outage_and_stops() -> None:
    async def scenario() -> list[str]:
        monitor = HeartbeatMonitor(interval_s=0.02, max_missed=2)
        monitor.register("core")
        seen: list[str] = []

        def on_lost(lost: object) -> None:
            for item in lost:  # type: ignore[union-attr]
                seen.append(item.source)

        task = asyncio.create_task(
            monitor.run(on_lost, poll_interval_s=0.005)  # type: ignore[arg-type]
        )
        await asyncio.sleep(0.12)
        assert seen == ["core"]
        monitor.beat("core", seq=1)
        monitor.request_stop()
        await asyncio.wait_for(task, timeout=1.0)
        return seen

    assert asyncio.run(scenario()) == ["core"]


def test_named_pipes_require_windows() -> None:
    if sys.platform == "win32":
        pytest.skip("Windows provides the real named-pipe implementation")
    with pytest.raises(OSError):
        NamedPipeServer()
    with pytest.raises(OSError):
        NamedPipeClient()


def test_watchdog_imports_do_not_touch_windows_apis() -> None:
    for name in ("watchdog", "watchdog.heartbeat", "watchdog.service"):
        importlib.import_module(name)
    if sys.platform != "win32":
        import watchdog.heartbeat as heartbeat_module

        assert not hasattr(heartbeat_module, "_kernel32")
        assert not hasattr(service, "_kernel32")


# ---------------------------------------------------------------------------
# Service configuration and backoff
# ---------------------------------------------------------------------------
def test_service_config_is_localsystem_auto_start() -> None:
    config = service.build_service_config(install_dir=r"D:\Vespera")
    assert config["service_name"] == "VesperaWatchdogService"
    assert config["start_type"] == "auto"
    assert config["account"] == "LocalSystem"
    assert config["arguments"] == "--service"
    assert config["executable"] == r"D:\Vespera\watchdog\VesperaWatchdog.exe"
    assert config["heartbeat"]["interval_ms"] == 500
    assert config["heartbeat"]["max_missed"] == 3
    assert config["restart_policy"]["actions"][0]["delay_ms"] == 1000


def test_restart_policy_shape() -> None:
    policy = service.build_restart_policy()
    assert policy["reset_period_ms"] == 86_400_000
    assert [item["action"] for item in policy["actions"]] == ["restart", "restart", "restart"]
    assert [item["delay_ms"] for item in policy["actions"]] == [1000, 2000, 5000]


def test_restart_backoff_delays_and_cap() -> None:
    backoff = service.RestartBackoff()
    assert [backoff.delay_for(attempt) for attempt in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 8.0]
    assert backoff.delay_for(20) == backoff.max_delay_s
    with pytest.raises(ValueError):
        backoff.delay_for(0)


def test_supervisor_backoff_resets_after_quiet_period() -> None:
    clock = FakeClock()
    launched: list[int] = []
    supervisor = service.CoreSupervisor(lambda: launched.append(1) or 111, clock=clock)

    assert supervisor.note_crash() == 1.0
    assert supervisor.note_crash() == 2.0
    assert supervisor.note_crash() == 4.0
    clock.advance(service.RestartBackoff().reset_after_s + 1)
    assert supervisor.note_crash() == 1.0
    assert launched == []
    assert supervisor.attempts == 1


def test_supervisor_start_uses_launcher_pid() -> None:
    supervisor = service.CoreSupervisor(lambda: 4321)
    assert supervisor.start() == 4321
    assert supervisor.pid == 4321
    supervisor.note_healthy()
    assert supervisor.attempts == 0


# ---------------------------------------------------------------------------
# Task Scheduler definitions
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("trigger", list(service.TASK_TRIGGERS))
def test_task_xml_builder_uses_expected_trigger_and_privileges(trigger: str) -> None:
    xml_text = service.build_task_scheduler_xml(trigger=trigger, args="--pulse")
    root = ET.fromstring(xml_text)
    assert root.tag == f"{{{service.TASK_NAMESPACE}}}Task"
    run_level = root.find(".//t:Principals/t:Principal/t:RunLevel", TASK_NS)
    assert run_level is not None and run_level.text == "HighestAvailable"
    user = root.find(".//t:Principals/t:Principal/t:UserId", TASK_NS)
    assert user is not None and user.text == "S-1-5-18"
    command = root.find(".//t:Actions/t:Exec/t:Command", TASK_NS)
    assert command is not None and command.text.endswith("VesperaWatchdog.exe")
    arguments = root.find(".//t:Actions/t:Exec/t:Arguments", TASK_NS)
    assert arguments is not None and arguments.text == "--pulse"


@pytest.mark.parametrize(
    ("trigger", "tag"),
    [
        ("Startup", "BootTrigger"),
        ("LogOn", "LogonTrigger"),
        ("Unlock", "SessionStateChangeTrigger"),
        ("Resume", "EventTrigger"),
    ],
)
def test_task_xml_builder_trigger_elements(trigger: str, tag: str) -> None:
    root = ET.fromstring(service.build_task_scheduler_xml(trigger=trigger))
    assert root.find(f".//t:{tag}", TASK_NS) is not None


def test_task_xml_builder_rejects_unknown_trigger() -> None:
    with pytest.raises(ValueError):
        service.build_task_scheduler_xml(trigger="Shutdown")


def test_shipped_task_files_are_valid_and_match_triggers() -> None:
    tasks_dir = ROOT / "watchdog" / "tasks"
    for filename, expected in TRIGGER_TAGS.items():
        path = tasks_dir / filename
        assert path.exists(), f"missing task definition: {filename}"
        root = ET.parse(path).getroot()
        assert root.find(f".//t:{expected}", TASK_NS) is not None, filename
        run_level = root.find(".//t:Principals/t:Principal/t:RunLevel", TASK_NS)
        assert run_level is not None and run_level.text == "HighestAvailable"
        user = root.find(".//t:Principals/t:Principal/t:UserId", TASK_NS)
        assert user is not None and user.text == "S-1-5-18"
        trigger_text = ET.tostring(root, encoding="unicode")
        assert "VesperaWatchdog.exe" in trigger_text
        assert "--pulse" in trigger_text


def test_session_guard_defines_all_four_triggers() -> None:
    guard = service.VesperaSessionGuard()
    definitions = guard.definitions()
    assert set(definitions) == set(service.TASK_TRIGGERS)
    assert guard.task_path("Startup") == r"\Vespera\VesperaStartup"
    for trigger, xml_text in definitions.items():
        root = ET.fromstring(xml_text)
        run_level = root.find(".//t:Principals/t:Principal/t:RunLevel", TASK_NS)
        assert run_level is not None and run_level.text == "HighestAvailable", trigger
        command = root.find(".//t:Actions/t:Exec/t:Command", TASK_NS)
        assert command is not None and command.text.endswith("VesperaWatchdog.exe")
    with pytest.raises(ValueError):
        guard.task_name("Shutdown")


def test_shipped_tasks_match_session_guard_uris() -> None:
    for filename, trigger in zip(TRIGGER_TAGS, service.TASK_TRIGGERS, strict=False):
        root = ET.parse(ROOT / "watchdog" / "tasks" / filename).getroot()
        uri = root.find(".//t:URI", TASK_NS)
        assert uri is not None
        assert uri.text == service.SessionGuard().task_path(trigger)


def test_scheduled_task_xml_declares_utf8() -> None:
    for path in sorted((ROOT / "watchdog" / "tasks").glob("vespera_*.xml")):
        header = path.read_text(encoding="utf-8").splitlines()[0]
        assert 'encoding="UTF-8"' in header, path.name


# ---------------------------------------------------------------------------
# Model manifest and installer declarations
# ---------------------------------------------------------------------------
KNOWN_ROLES = {"llm", "stt", "tts", "vlm", "embeddings", "vad"}


def _models() -> dict:
    return json.loads((ROOT / "installer" / "models.json").read_text(encoding="utf-8"))


def test_models_manifest_schema_is_coherent() -> None:
    manifest = _models()
    assert manifest["profile"] == "tier_1_16gb_8vram"
    models = manifest["models"]
    assert models, "models.json must declare the tier-1 set"
    ids = [item["id"] for item in models]
    assert len(ids) == len(set(ids)), "model ids must be unique"
    assert {item["role"] for item in models} <= KNOWN_ROLES
    assert {item["role"] for item in models} == KNOWN_ROLES
    for item in models:
        assert item["kind"] in {"file", "hf_snapshot"}
        assert item["source"].startswith("https://")
        assert item["approx_size_mb"] > 0
        assert isinstance(item["required"], bool)
        if item["sha256"] is None and item["revision"] is None:
            assert item["unverified"] is True, item["id"]


def test_models_manifest_never_invents_hashes() -> None:
    for item in _models()["models"]:
        digest = item["sha256"]
        assert digest is None or (len(digest) == 64 and all(c in "0123456789abcdefABCDEF" for c in digest))


def test_installer_iss_declares_windows_11_and_admin() -> None:
    text = (ROOT / "installer" / "Vespera.iss").read_text(encoding="utf-8")
    assert "AppId={{7C4E2B1A-9F3D-4E6B-8A2C-5D1F0B7E9C43}" in text
    assert "MinVersion=10.0.22000" in text
    assert "DefaultDirName=C:\\Vespera" in text
    assert "PrivilegesRequired=admin" in text
    assert "ArchitecturesInstallIn64BitMode=x64compatible" in text
    assert "OutputBaseFilename=Vespera_Setup" in text
    assert "VesperaWatchdogService" in text
    assert "[UninstallRun]" in text
    assert "SignTool=signtool" in text, "signing hooks must stay documented"
    assert "MinimumFreeMegabytes = 25600" in text


def test_installer_scripts_are_ascii() -> None:
    paths = [
        ROOT / "installer" / "Vespera.iss",
        ROOT / "installer" / "bootstrap.ps1",
        ROOT / "installer" / "power.ps1",
        ROOT / "installer" / "fetch_models.ps1",
        ROOT / "installer" / "build_setup.ps1",
        ROOT / "watchdog" / "install_guard.ps1",
    ]
    for path in paths:
        raw = path.read_bytes()
        raw.decode("ascii")  # raises UnicodeDecodeError if a smart quote sneaks in


def test_install_guard_covers_service_and_four_triggers() -> None:
    text = (ROOT / "watchdog" / "install_guard.ps1").read_text(encoding="utf-8")
    for trigger in ("VesperaStartup", "VesperaLogOn", "VesperaUnlock", "VesperaResume"):
        assert trigger in text
    assert "sc.exe failure" in text
    assert "restart/1000/restart/2000/restart/5000" in text
    assert "LocalSystem" in text
    assert "VesperaCoreHeartbeat" in text


# ---------------------------------------------------------------------------
# CI workflows
# ---------------------------------------------------------------------------
def test_ci_workflow_covers_both_platforms() -> None:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "ubuntu-latest" in text
    assert "windows-latest" in text
    assert "ruff" in text
    assert "pytest" in text
    assert 'python -m pip install -e ".[dev]"' in text


def test_release_workflow_publishes_checksummed_installer() -> None:
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "v*.*.*" in text
    assert "chickensoft-games/setup-godot@v1" in text
    assert "include-templates: true" in text
    assert "installer/build_setup.ps1" in text
    assert "SHA256SUMS.txt" in text
    assert "softprops/action-gh-release@v2" in text
    assert "contents: write" in text
    assert "Vespera_Setup.exe" in text


def test_workflows_parse_as_yaml_when_pyyaml_is_available() -> None:
    yaml = pytest.importorskip("yaml", reason="PyYAML is optional in the dev environment")
    for name in ("ci.yml", "release.yml"):
        path = ROOT / ".github" / "workflows" / name
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict), name
        assert "jobs" in data, name
        triggers = data.get("on", data.get(True))
        assert triggers is not None, f"{name} has no trigger block"
