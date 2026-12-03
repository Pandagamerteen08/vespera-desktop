"""Vespera command-line diagnostics.

Subcommands are intentionally read-mostly and safe to run while the companion is
live. They never start long-running tasks, never write to the repository's
``var/`` directory unless explicitly pointed there, and return exit codes instead
of calling ``sys.exit`` so they are testable.

    vespera doctor     hardware, disk, settings and dependency preflight
    vespera status     effective settings summary
    vespera actions    desktop action catalog with risk levels
    vespera memory     inspect or query the local memory ledger
    vespera journal    read her private mood journal
    vespera timeline   important dates and the callback she would use
    vespera backup     snapshot, verify or restore the memory database
    vespera simulate   run one offline persona turn
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.config import (
    ConfigError,
    RuntimeConfig,
    load_profile,
    load_runtime_config,
)
from core.disk_guard import DiskGuard
from core.hardware import HardwareInfo, detect_hardware, format_report
from core.settings import SettingsStore

_OPTIONAL_DEPENDENCIES: tuple[tuple[str, str, str], ...] = (
    ("llama_cpp", "local LLM inference", "pip install 'vespera[llm]'"),
    ("faster_whisper", "speech recognition", "pip install 'vespera[stt]'"),
    ("TTS", "speech synthesis", "pip install 'vespera[tts]'"),
    ("onnxruntime", "Silero VAD and embeddings", "pip install 'vespera[vad]'"),
    ("dxcam", "DXGI screen capture", "pip install 'vespera[vision]'"),
    ("win32api", "Windows desktop control (pywin32)", "pip install 'vespera[desktop]'"),
    ("websockets", "overlay IPC", "pip install 'vespera[avatar]'"),
    ("psutil", "process telemetry", "pip install 'vespera[desktop]'"),
)

_DEFAULT_SETTINGS = "var/settings.json"
_DEFAULT_TEXT = "Hmph. You finally decided to test me, idiot?"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _dependency_report() -> dict[str, dict[str, Any]]:
    report: dict[str, dict[str, Any]] = {}
    for module, purpose, hint in _OPTIONAL_DEPENDENCIES:
        try:
            available = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError, ModuleNotFoundError):
            available = False
        report[module] = {
            "available": available,
            "purpose": purpose,
            "install": hint,
        }
    return report


def _safe_settings(path: str, base: RuntimeConfig | None) -> SettingsStore:
    """Build a settings store, tolerating a broken runtime configuration."""

    try:
        return SettingsStore(path, base=base)
    except ConfigError:
        return SettingsStore(path, base=RuntimeConfig())


def _min_free_gb(tier: str) -> float:
    try:
        return float(load_profile(tier).disk.min_free_gb)
    except Exception:
        return 25.0


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True))


def _disk_target(install_dir: str | None) -> str:
    if install_dir:
        return install_dir
    return str(Path.cwd())


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def _cmd_doctor(args: argparse.Namespace) -> int:
    blockers: list[str] = []
    warnings: list[str] = []

    config_error: str | None = None
    try:
        runtime: RuntimeConfig | None = load_runtime_config()
    except ConfigError as exc:
        config_error = str(exc)
        runtime = None
        blockers.append(f"runtime configuration invalid: {exc}")

    store = _safe_settings(args.settings, runtime)
    if store.last_error:
        warnings.append(f"settings file recovered from corruption: {store.last_error}")
    try:
        effective = store.to_runtime()
    except Exception as exc:  # defensive: overrides should already be validated
        effective = RuntimeConfig()
        blockers.append(f"settings overrides rejected: {exc}")

    try:
        info = detect_hardware()
    except Exception as exc:  # pragma: no cover - detect_hardware is guarded
        info = HardwareInfo(
            os_name="unknown",
            os_version="unknown",
            cpu_threads=1,
            ram_gb=0.0,
            gpu_name="unknown",
            vram_mb=0.0,
            primary_disk_free_gb=None,
            is_windows=False,
            detected_tier="tier_1_16gb_8vram",
            notes=(f"hardware detection failed: {exc}",),
        )
        warnings.append("hardware detection failed; see report notes")

    tier = effective.core.hardware_tier
    if tier == "auto":
        tier = info.detected_tier
    guard = DiskGuard(
        _disk_target(args.install_dir),
        _min_free_gb(tier),
        disk_usage=shutil.disk_usage,
    )
    disk = guard.check()
    if not disk.ok:
        blockers.append(
            f"disk space below safety buffer at {disk.path}: "
            f"{disk.free_gb:.1f} GB free, {disk.min_free_gb:.0f} GB required"
            if disk.probe_error is None
            else f"cannot read disk space at {disk.path}: {disk.probe_error}"
        )
    if info.ram_gb and info.ram_gb < 15.0:
        warnings.append(
            f"system RAM {info.ram_gb:.1f} GB is below the tier-1 baseline of 16 GB; "
            "expect heavy DDR5 paging"
        )

    dependencies = _dependency_report()
    missing = [name for name, entry in dependencies.items() if not entry["available"]]
    if missing:
        warnings.append(
            "optional dependencies missing (core still runs with fallbacks): "
            + ", ".join(sorted(missing))
        )

    payload = {
        "healthy": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "hardware": info.as_dict(),
        "disk": disk.as_dict(),
        "config": {
            "ok": config_error is None,
            "error": config_error,
            "tier": tier,
            "tier_source": "settings" if effective.core.hardware_tier != "auto" else "detected",
        },
        "settings": {
            "path": str(store.path),
            "overrides": store.overrides,
            "last_error": store.last_error,
            "corrupt_backup": str(store.corrupt_backup) if store.corrupt_backup else None,
        },
        "dependencies": dependencies,
    }

    if args.json:
        _print_json(payload)
        return 0 if not blockers else 1

    print(format_report(info))
    print()
    print(f"Settings:      {store.path}")
    print(f"Disk check:    {disk.path}")
    if disk.probe_error is None:
        print(
            f"Free space:    {disk.free_gb:.1f} GB "
            f"(policy minimum {disk.min_free_gb:.0f} GB)"
        )
    else:
        print(f"Free space:    unreadable ({disk.probe_error})")
    print(f"Runtime config: {'OK' if config_error is None else 'ERROR: ' + str(config_error)}")
    print()
    print("Optional dependencies:")
    for name, entry in dependencies.items():
        status = "ok     " if entry["available"] else "missing"
        print(f"  [{status}] {name:<15} {entry['purpose']}")
        if not entry["available"]:
            print(f"            install: {entry['install']}")
    if warnings:
        print()
        print("Warnings:")
        for warning in warnings:
            print(f"  - {warning}")
    if blockers:
        print()
        print("Blockers:")
        for blocker in blockers:
            print(f"  - {blocker}")
        print()
        print("Doctor result: NOT READY")
        return 1
    print()
    print("Doctor result: READY")
    return 0


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def _cmd_status(args: argparse.Namespace) -> int:
    store = _safe_settings(args.settings, None)
    runtime = store.to_runtime()
    try:
        info = detect_hardware()
    except Exception:  # pragma: no cover - guarded
        info = None

    from avatar_3d.overlay import PROTOCOL_VERSION
    from core.ipc import DEFAULT_OVERLAY_PORT

    tier = runtime.core.hardware_tier
    if tier == "auto":
        tier = info.detected_tier if info else "auto (undetected)"

    payload = {
        "tier": tier,
        "settings_path": str(store.path),
        "overrides": store.overrides,
        "last_error": store.last_error,
        "avatar": {
            "name": runtime.avatar.name,
            "engine": runtime.avatar.engine,
            "resolution": runtime.avatar.resolution,
            "fps": runtime.avatar.fps,
            "always_on_top": runtime.avatar.always_on_top,
        },
        "voice": {
            "primary_language": runtime.voice.primary_language,
            "secondary_languages": list(runtime.voice.secondary_languages),
            "subtitles": runtime.voice.subtitles,
            "barge_in": runtime.voice.barge_in,
        },
        "persona": {
            "tsundere": runtime.persona.tsundere,
            "dere": runtime.persona.dere,
            "yandere": runtime.persona.yandere,
            "proactivity": runtime.persona.proactivity,
        },
        "permissions": runtime.permissions.as_dict(),
        "overlay": {
            "port": DEFAULT_OVERLAY_PORT,
            "protocol_version": PROTOCOL_VERSION,
        },
    }

    if args.json:
        _print_json(payload)
        return 0

    print("Vespera status")
    print("--------------")
    print(f"Settings:      {store.path}")
    print(f"Tier:          {tier}")
    print(
        f"Avatar:        {runtime.avatar.name} ({runtime.avatar.engine}, "
        f"{runtime.avatar.resolution} @ {runtime.avatar.fps} FPS)"
    )
    print(
        f"Languages:     {runtime.voice.primary_language} primary, "
        f"{', '.join(runtime.voice.secondary_languages) or 'none'} secondary"
    )
    print(f"Subtitles:     {'on' if runtime.voice.subtitles else 'off'}")
    print(
        "Persona:       "
        f"tsundere {runtime.persona.tsundere:.2f}, dere {runtime.persona.dere:.2f}, "
        f"yandere {runtime.persona.yandere:.2f}, proactivity {runtime.persona.proactivity:.2f}"
    )
    print(f"Control level: {runtime.permissions.control_level}")
    print(f"Overlay IPC:   ws://127.0.0.1:{DEFAULT_OVERLAY_PORT} (protocol v{PROTOCOL_VERSION})")
    if store.overrides:
        print(f"Overrides:     {', '.join(sorted(store.overrides))}")
    if store.last_error:
        print(f"Settings note: {store.last_error}")
    return 0


# ---------------------------------------------------------------------------
# journal
# ---------------------------------------------------------------------------
def _cmd_journal(args: argparse.Namespace) -> int:
    from brain.journal import MoodJournal

    store = _safe_settings(args.settings, None)
    runtime = store.to_runtime()
    path = Path(args.path) if args.path else Path(runtime.core.data_dir) / "journal.jsonl"
    journal = MoodJournal(path)

    if args.digest:
        print(journal.digest(days=args.days))
        return 0

    entries = journal.entries(limit=args.limit)
    if args.json:
        _print_json([entry.as_payload() for entry in entries])
        return 0
    if not entries:
        print(f"No journal entries at {path}")
        return 0
    for entry in entries:
        print(entry.to_markdown())
        print()
    print(f"{len(entries)} entry(ies) in {path}")
    return 0


# ---------------------------------------------------------------------------
# timeline
# ---------------------------------------------------------------------------
def _cmd_timeline(args: argparse.Namespace) -> int:
    from brain.memory import MemoryStore
    from brain.timeline import TimelineKeeper

    store = _safe_settings(args.settings, None)
    runtime = store.to_runtime()
    db_path = Path(args.db) if args.db else Path(runtime.core.data_dir) / "vespera_state.db"
    if not db_path.exists():
        print(f"No memory database at {db_path}", file=sys.stderr)
        return 1

    memory = MemoryStore(db_path)
    try:
        keeper = TimelineKeeper(memory)
        upcoming = keeper.upcoming(days=args.days)
        callback = keeper.best_callback()
        if args.json:
            _print_json(
                {
                    "upcoming": [
                        {"date": date.as_payload(), "days": days} for date, days in upcoming
                    ],
                    "callback": callback.as_payload() if callback is not None else None,
                }
            )
            return 0
        if not upcoming:
            print(f"Nothing on the calendar in the next {args.days} day(s).")
        for date, days in upcoming:
            when = "today" if days == 0 else f"in {days} day(s)"
            print(f"{when:<14} {date.label} ({date.kind})")
        if callback is not None:
            print()
            print(f"Callback: {callback.text}")
        return 0
    finally:
        memory.close()


# ---------------------------------------------------------------------------
# backup
# ---------------------------------------------------------------------------
def _cmd_backup(args: argparse.Namespace) -> int:
    from core.backup import BackupPolicy, MemoryBackup

    store = _safe_settings(args.settings, None)
    runtime = store.to_runtime()
    db_path = Path(args.db) if args.db else Path(runtime.core.data_dir) / "vespera_state.db"
    directory = Path(args.directory) if args.directory else db_path.parent / "backups"
    backup = MemoryBackup(db_path, directory, policy=BackupPolicy(keep=args.keep))

    if args.action == "list":
        entries = backup.entries()
        if args.json:
            _print_json([entry.as_payload() for entry in entries])
            return 0
        if not entries:
            print(f"No backups in {directory}")
            return 0
        print(f"{'NAME':<46} {'BYTES':>10}  SHA256")
        for entry in entries:
            print(f"{entry.name:<46} {entry.bytes:>10}  {entry.sha256[:16]}")
        print(f"\n{len(entries)} backup(s) in {directory}")
        return 0

    if args.action == "verify":
        entries = backup.entries()
        broken = [entry.name for entry in entries if not backup.verify(entry)]
        if args.json:
            _print_json({"checked": len(entries), "corrupt": broken})
            return 1 if broken else 0
        if not entries:
            print(f"No backups in {directory}")
            return 0
        for name in broken:
            print(f"CORRUPT  {name}", file=sys.stderr)
        print(f"{len(entries) - len(broken)}/{len(entries)} backup(s) verified")
        return 1 if broken else 0

    if args.action == "restore":
        if not args.name:
            print("backup restore needs a name (see: vespera backup list)", file=sys.stderr)
            return 2
        try:
            target = backup.restore(args.name)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Cannot restore {args.name}: {exc}", file=sys.stderr)
            return 1
        print(f"Restored {args.name} -> {target}")
        return 0

    try:
        entry = backup.create(reason=args.reason, force=args.force)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if entry is None:
        print("Skipped: a backup already exists inside the minimum interval (use --force).")
        return 0
    if args.json:
        _print_json(entry.as_payload())
        return 0
    print(f"Backed up {entry.bytes} bytes to {entry.path}")
    print(f"sha256 {entry.sha256}")
    return 0


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------
def _cmd_actions(args: argparse.Namespace) -> int:
    from core.permissions import RiskLevel
    from vision_desktop.actions import DEFAULT_ACTIONS

    actions = list(DEFAULT_ACTIONS)
    if args.risk:
        wanted = RiskLevel.parse(args.risk)
        actions = [action for action in actions if action.risk is wanted]

    if args.json:
        _print_json([action.as_dict() for action in actions])
        return 0

    print("Vespera desktop action catalog")
    print("------------------------------")
    if not actions:
        print(f"No actions at risk level {args.risk!r}.")
        return 0
    print(f"{'ID':<34} {'RISK':<12} {'CATEGORY':<9} LABEL")
    for action in actions:
        print(f"{action.id:<34} {action.risk.name:<12} {action.category:<9} {action.label}")
    print()
    print(f"{len(actions)} action(s) shown.")
    return 0


# ---------------------------------------------------------------------------
# memory
# ---------------------------------------------------------------------------
def _cmd_memory(args: argparse.Namespace) -> int:
    from brain.memory import MemoryStore

    store = _safe_settings(args.settings, None)
    runtime = store.to_runtime()
    db_path = Path(args.db) if args.db else Path(runtime.core.data_dir) / "vespera_state.db"
    if not db_path.exists():
        print(f"No memory database at {db_path}", file=sys.stderr)
        return 1

    try:
        memory = MemoryStore(db_path)
    except Exception as exc:
        print(f"Cannot open memory database {db_path}: {exc}", file=sys.stderr)
        return 1
    try:
        stats = memory.stats()
        hits = []
        if args.recall:
            hits = [
                {"kind": hit.kind, "id": hit.id, "text": hit.text, "score": hit.score}
                for hit in memory.recall(args.recall, k=5)
            ]
    except Exception as exc:
        print(f"Memory query failed: {exc}", file=sys.stderr)
        return 1
    finally:
        memory.close()

    payload = {"path": str(db_path), "stats": stats, "hits": hits}
    if args.json:
        _print_json(payload)
        return 0

    print(f"Memory database: {db_path}")
    print(f"Episodes:        {stats['episodes']}")
    print(f"Summaries:       {stats['summaries']}")
    print(f"Facts:           {stats['facts']}")
    print(f"Embeddings:      {stats['vectors']} (dim {stats['embedding_dim']})")
    if args.recall:
        print()
        print(f"Recall for {args.recall!r}:")
        if not hits:
            print("  no matches")
        for hit in hits:
            print(f"  - [{hit['score']:.3f}] {hit['kind']}: {hit['text'][:160]}")
    return 0


# ---------------------------------------------------------------------------
# simulate
# ---------------------------------------------------------------------------
def _cmd_simulate(args: argparse.Namespace) -> int:
    try:
        from brain.memory import MemoryStore
        from core.orchestrator import VesperaCore
    except Exception as exc:  # pragma: no cover - import guard for partial installs
        print(f"Cannot import the orchestrator: {exc}", file=sys.stderr)
        return 1

    store = _safe_settings(args.settings, None)
    runtime = store.to_runtime()
    memory = MemoryStore(":memory:")
    core = VesperaCore(
        runtime=replace(runtime),
        memory=memory,
        collect_optional_subsystems=False,
    )
    try:
        envelope = asyncio.run(core.handle_transcript(args.text))
    except Exception as exc:
        print(f"Simulation failed: {exc}", file=sys.stderr)
        return 1
    finally:
        memory.close()

    payload = {
        **envelope.as_payload(),
        "parsed": envelope.parsed,
        "tone": core.relationship.tone,
        "intimacy_tier": core.relationship.intimacy_tier,
    }
    if args.json:
        _print_json(payload)
        return 0

    print(f"You:      {args.text}")
    print(
        f"Vespera:  {envelope.reply} "
        f"[{envelope.emotion}, {envelope.language}, intensity {envelope.intensity:.2f}]"
    )
    print(f"Parsed:   {'yes' if envelope.parsed else 'no (plain prose fallback)'}")
    print(f"Tone:     {core.relationship.tone} (intimacy tier {core.relationship.intimacy_tier})")
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vespera",
        description="Local 3D desktop companion diagnostics.",
    )
    subparsers = parser.add_subparsers(dest="command")

    doctor = subparsers.add_parser("doctor", help="preflight hardware, disk and dependencies")
    doctor.add_argument("--json", action="store_true", help="machine-readable output")
    doctor.add_argument("--settings", default=_DEFAULT_SETTINGS, help="settings override file")
    doctor.add_argument("--install-dir", default=None, help="directory whose drive is checked")
    doctor.set_defaults(handler=_cmd_doctor)

    status = subparsers.add_parser("status", help="show effective settings")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    status.add_argument("--settings", default=_DEFAULT_SETTINGS, help="settings override file")
    status.set_defaults(handler=_cmd_status)

    actions = subparsers.add_parser("actions", help="list the desktop action catalog")
    actions.add_argument(
        "--risk",
        default=None,
        choices=("safe", "playful", "intrusive", "destructive"),
        help="filter by risk level",
    )
    actions.add_argument("--json", action="store_true", help="machine-readable output")
    actions.set_defaults(handler=_cmd_actions)

    memory = subparsers.add_parser("memory", help="inspect or query the memory ledger")
    memory.add_argument("--db", default=None, help="database path")
    memory.add_argument("--recall", default=None, help="semantic query")
    memory.add_argument("--json", action="store_true", help="machine-readable output")
    memory.add_argument("--settings", default=_DEFAULT_SETTINGS, help="settings override file")
    memory.set_defaults(handler=_cmd_memory)

    journal = subparsers.add_parser("journal", help="read her private mood journal")
    journal.add_argument("--digest", action="store_true", help="digest instead of full entries")
    journal.add_argument("--days", type=int, default=7, help="digest window in days")
    journal.add_argument("--limit", type=int, default=5, help="how many entries to print")
    journal.add_argument("--path", default=None, help="journal file path")
    journal.add_argument("--settings", default=_DEFAULT_SETTINGS, help="settings override file")
    journal.add_argument("--json", action="store_true", help="machine-readable output")
    journal.set_defaults(handler=_cmd_journal)

    timeline = subparsers.add_parser("timeline", help="important dates and callbacks")
    timeline.add_argument("--days", type=int, default=14, help="look-ahead window")
    timeline.add_argument("--db", default=None, help="database path")
    timeline.add_argument("--settings", default=_DEFAULT_SETTINGS, help="settings override file")
    timeline.add_argument("--json", action="store_true", help="machine-readable output")
    timeline.set_defaults(handler=_cmd_timeline)

    backup = subparsers.add_parser(
        "backup", help="snapshot, verify or restore the memory database"
    )
    backup.add_argument(
        "action", nargs="?", default="create", choices=("create", "list", "verify", "restore")
    )
    backup.add_argument("name", nargs="?", default=None, help="backup name to restore")
    backup.add_argument("--reason", default="manual", help="label stored in the file name")
    backup.add_argument("--keep", type=int, default=7, help="how many snapshots to retain")
    backup.add_argument("--force", action="store_true", help="ignore the minimum interval")
    backup.add_argument("--db", default=None, help="database path")
    backup.add_argument("--directory", default=None, help="backup directory")
    backup.add_argument("--settings", default=_DEFAULT_SETTINGS, help="settings override file")
    backup.add_argument("--json", action="store_true", help="machine-readable output")
    backup.set_defaults(handler=_cmd_backup)

    simulate = subparsers.add_parser("simulate", help="run one offline persona turn")
    simulate.add_argument("--text", default=_DEFAULT_TEXT, help="user utterance")
    simulate.add_argument("--json", action="store_true", help="machine-readable output")
    simulate.add_argument("--settings", default=_DEFAULT_SETTINGS, help="settings override file")
    simulate.set_defaults(handler=_cmd_simulate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    return int(handler(args))


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
