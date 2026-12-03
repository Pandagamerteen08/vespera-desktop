"""End-to-end wiring tests: settings -> menu -> router -> overlay transport."""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path

from brain.memory import MemoryStore
from core.events import EventType, make_event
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
        assert status["version"] == "0.5.0"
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


def test_a_compliment_moves_affection(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        before = core.relationship.axes.affection
        asyncio.run(core.handle_transcript("you are honestly so cute about this"))
        assert core.relationship.axes.affection > before
        status = core.status()
        assert status["affect"]["interaction"] == "compliment"
        assert status["affect"]["hits"]
    finally:
        memory.close()


def test_an_insult_costs_affection_and_raises_irritation(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        affection = core.relationship.axes.affection
        irritation = core.relationship.axes.irritation_anger
        asyncio.run(core.handle_transcript("you are useless and stupid, honestly"))
        assert core.relationship.axes.affection < affection
        assert core.relationship.axes.irritation_anger > irritation
        assert core.status()["affect"]["interaction"] == "insult"
    finally:
        memory.close()


def test_wake_phrase_is_stripped_before_the_turn(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        asyncio.run(core.handle_transcript("Vespera, what time is it?"))
        wake = core.status()["wake_word"]
        assert wake["triggered"] is True
        assert wake["command"] == "what time is it?"
        assert core.session.summary()["turns"] > 0
    finally:
        memory.close()


def test_deep_work_silences_proactive_behaviour(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        core.note_window("Code.exe", "orchestrator.py", now=0.0)
        later = core.note_window("Code.exe", "orchestrator.py", now=1600.0)
        assert later.activity == "deep_work"
        assert later.interruption_budget == 0
        assert asyncio.run(core.proactive_tick(now=1600.0)) is None
        assert core.status()["focus"]["activity"] == "deep_work"
    finally:
        memory.close()


def test_anniversary_reaches_the_prompt_rules(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        today = datetime.date.today()
        core.timeline.remember_date(
            "him", "birthday", "his birthday", month=today.month, day=today.day
        )
        rules = core._context_rules()
        assert any("his birthday" in rule for rule in rules)
        assert core.status()["timeline"]
    finally:
        memory.close()


def test_habits_learn_from_window_events(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        for _ in range(3):
            core.note_window("Code.exe", "orchestrator.py")
        habits = core.status()["habits"]
        assert habits["samples"] == 3
        assert habits["top_activity"] == "code.exe"
    finally:
        memory.close()


def test_maintenance_writes_one_journal_entry(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "state.db")
    store = SettingsStore(tmp_path / "settings.json")
    core = VesperaCore(
        settings=store,
        memory=memory,
        data_dir=tmp_path,
        collect_optional_subsystems=True,
    )
    try:
        asyncio.run(core.run_maintenance())
        entries = core.journal.entries()
        assert len(entries) == 1
        assert entries[0].lines
        assert (tmp_path / "journal.jsonl").exists()
    finally:
        memory.close()


def test_user_actions_are_loaded_from_the_data_dir(tmp_path: Path) -> None:
    payload = {
        "version": 1,
        "actions": [
            {
                "id": "open-notes",
                "label": "Open notes",
                "command": ["notepad.exe"],
                "category": "app",
                "risk": "safe",
                "confirm": False,
            }
        ],
    }
    (tmp_path / "user_actions.json").write_text(json.dumps(payload), encoding="utf-8")
    memory = MemoryStore(tmp_path / "state.db")
    store = SettingsStore(tmp_path / "settings.json")
    core = VesperaCore(
        settings=store,
        memory=memory,
        data_dir=tmp_path,
        collect_optional_subsystems=True,
    )
    try:
        assert core.user_action_count == 1
        assert core.status()["actions"]["user_defined"] == 1
        assert "user.open-notes" in core.actions.ids()
    finally:
        memory.close()


def test_window_focus_event_feeds_the_focus_tracker(tmp_path: Path) -> None:
    core, _store, memory = _core(tmp_path)
    try:
        event = make_event(
            EventType.DESKTOP_WINDOW_FOCUS,
            source="vision",
            payload={"window": {"process": "Code.exe", "title": "notes.md"}},
        )
        asyncio.run(core._on_window_focus(event))
        focus = core.status()["focus"]
        assert focus["app"] == "Code.exe"
        assert focus["interruption_budget"] >= 1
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
