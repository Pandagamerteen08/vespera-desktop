"""End-to-end wiring tests: settings -> menu -> router -> overlay transport."""

from __future__ import annotations

import asyncio
from pathlib import Path

from brain.memory import MemoryStore
from core.ipc import InMemoryOverlayServer
from core.orchestrator import VesperaCore
from core.settings import SettingsStore


def _core(tmp_path: Path) -> tuple[VesperaCore, SettingsStore, MemoryStore]:
    memory = MemoryStore(tmp_path / "state.db")
    store = SettingsStore(tmp_path / "settings.json")
    core = VesperaCore(settings=store, memory=memory, collect_optional_subsystems=True)
    return core, store, memory


def test_core_has_router_menu_and_session(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        status = core.status()
        assert status["settings"] is not None
        assert status["menu"] is not None
        assert status["router"]["registered"] == 0
        assert status["session"]["turns"] == 0
        assert status["version"] == "0.3.0"
    finally:
        memory.close()


def test_menu_item_updates_settings_and_pacing(tmp_path: Path) -> None:
    core, store, memory = _core(tmp_path)
    try:
        result = asyncio.run(core.apply_menu_item("fps", 120))
        assert result.handled is True
        assert store.to_runtime().avatar.fps == 120
        assert core.pacing.current_fps == 120
        # The settings subscriber applied the new runtime to the live core.
        assert core.runtime.avatar.fps == 120
    finally:
        memory.close()


def test_overlay_menu_select_is_applied_through_ipc(tmp_path: Path) -> None:
    core, store, memory = _core(tmp_path)
    server = InMemoryOverlayServer(bus=core.bus)
    core.attach_overlay_server(server)
    try:
        asyncio.run(server.deliver({"v": 1, "type": "menu.select", "item": "fps", "value": 30}))
        assert store.to_runtime().avatar.fps == 30
        assert server.last_sent("overlay.menu") is not None
        assert server.received == 1
        assert server.errors == 0
    finally:
        memory.close()


def test_proactive_actions_are_routed(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        outcome = asyncio.run(core.router.execute("avatar.expression:jealous"))
        assert outcome.ok
        assert core.expressions.preset == "jealous"
        assert core.session.summary()["turns"] == 0
    finally:
        memory.close()


def test_session_accounting_in_full_turn(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        asyncio.run(core.handle_transcript("hello, are you there?"))
        summary = core.session.summary()
        assert summary["user_turns"] == 1
        assert summary["assistant_turns"] == 1
        assert summary["turns"] == 2
    finally:
        memory.close()
