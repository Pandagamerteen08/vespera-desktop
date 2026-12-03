"""Tests for the memory backup manager."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from core.backup import BackupPolicy, MemoryBackup


def _make_db(path: Path, *rows: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE episodes (id INTEGER PRIMARY KEY, text TEXT)")
        connection.executemany("INSERT INTO episodes (text) VALUES (?)", [(row,) for row in rows])
        connection.commit()
    finally:
        connection.close()
    return path


def _rows(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("SELECT text FROM episodes ORDER BY id")]
    finally:
        connection.close()


@pytest.fixture()
def memory(tmp_path: Path) -> MemoryBackup:
    db = _make_db(tmp_path / "data" / "vespera_state.db", "she remembered the rain")
    return MemoryBackup(db, tmp_path / "backups")


def test_create_snapshots_a_sqlite_database(memory: MemoryBackup) -> None:
    entry = memory.create(force=True, now=1_000.0)

    assert entry is not None
    assert entry.bytes > 0
    assert entry.reason == "manual"
    assert _rows(entry.path) == ["she remembered the rain"]


def test_name_shape(memory: MemoryBackup) -> None:
    entry = memory.create(force=True, reason="Shutdown Hook!", now=1_700_000_000.0)

    assert entry is not None
    assert entry.name == "vespera-memory-20231114-221320-shutdown-hook.db"


def test_sidecar_digest_matches_the_file(memory: MemoryBackup) -> None:
    entry = memory.create(force=True, now=1_000.0)
    assert entry is not None

    sidecar = entry.path.with_name(f"{entry.name}.sha256")
    assert sidecar.is_file()
    assert sidecar.read_text(encoding="utf-8").split()[0] == entry.sha256
    assert memory.verify(entry) is True


def test_entries_are_newest_first(memory: MemoryBackup) -> None:
    first = memory.create(force=True, now=1_000.0)
    second = memory.create(force=True, now=2_000.0)

    assert first is not None and second is not None
    assert [entry.name for entry in memory.entries()] == [second.name, first.name]


def test_throttle_returns_none(memory: MemoryBackup) -> None:
    assert memory.create(now=1_000.0) is not None
    assert memory.create(now=1_100.0) is None
    assert len(memory.entries()) == 1


def test_force_overrides_the_throttle(memory: MemoryBackup) -> None:
    memory.create(now=1_000.0)
    forced = memory.create(force=True, now=1_001.0)

    assert forced is not None
    assert len(memory.entries()) == 2


def test_missing_source_raises(tmp_path: Path) -> None:
    manager = MemoryBackup(tmp_path / "absent.db", tmp_path / "backups")

    with pytest.raises(FileNotFoundError):
        manager.create(force=True)


def test_empty_source_raises(tmp_path: Path) -> None:
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    manager = MemoryBackup(empty, tmp_path / "backups")

    with pytest.raises(FileNotFoundError):
        manager.create(force=True)


def test_verify_detects_a_hand_edited_backup(memory: MemoryBackup) -> None:
    entry = memory.create(force=True, now=1_000.0)
    assert entry is not None
    assert memory.verify(entry) is True

    with entry.path.open("ab") as handle:
        handle.write(b"tampered")

    assert memory.verify(entry) is False


def test_restore_round_trip(memory: MemoryBackup) -> None:
    entry = memory.create(force=True, now=1_000.0)
    assert entry is not None

    connection = sqlite3.connect(memory.db_path)
    try:
        connection.execute("DELETE FROM episodes")
        connection.commit()
    finally:
        connection.close()
    assert _rows(memory.db_path) == []

    restored = memory.restore(entry.name)

    assert restored == memory.db_path
    assert _rows(memory.db_path) == ["she remembered the rain"]


def test_restore_refuses_a_corrupt_backup(memory: MemoryBackup) -> None:
    entry = memory.create(force=True, now=1_000.0)
    assert entry is not None
    entry.path.write_bytes(b"not a database")

    with pytest.raises(ValueError, match="digest"):
        memory.restore(entry.name)


def test_restore_rejects_a_traversing_name(memory: MemoryBackup) -> None:
    memory.create(force=True, now=1_000.0)

    for name in ("../vespera-memory-20231114-221320-manual.db", "sub/dir.db", ".."):
        with pytest.raises(ValueError):
            memory.restore(name)


def test_prune_keeps_the_newest(memory: MemoryBackup) -> None:
    memory.policy = BackupPolicy(keep=4, min_interval_s=0.0)
    kept = [memory.create(force=True, now=float(index)) for index in range(1, 5)]
    memory.policy = BackupPolicy(keep=2, min_interval_s=0.0)

    removed = memory.prune()

    assert len(removed) == 2
    assert [entry.name for entry in memory.entries()] == [kept[3].name, kept[2].name]  # type: ignore[union-attr]
    for entry in kept[:2]:
        assert entry is not None
        assert not entry.path.exists()
        assert not entry.path.with_name(f"{entry.name}.sha256").exists()


def test_create_prunes_automatically(tmp_path: Path) -> None:
    db = _make_db(tmp_path / "vespera_state.db", "one")
    manager = MemoryBackup(db, tmp_path / "backups", policy=BackupPolicy(keep=2, min_interval_s=0.0))

    for index in range(3):
        manager.create(force=True, now=float(index))

    assert len(manager.entries()) == 2


def test_plain_file_copy(tmp_path: Path) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("not a database, just bytes\n", encoding="utf-8")
    manager = MemoryBackup(source, tmp_path / "backups")

    entry = manager.create(force=True, now=1_000.0)

    assert entry is not None
    assert entry.path.read_bytes() == source.read_bytes()
    assert manager.verify(entry) is True


def test_payload_is_json_serialisable(memory: MemoryBackup) -> None:
    entry = memory.create(force=True, now=1_000.0)
    assert entry is not None

    payload = entry.as_payload()

    assert json.loads(json.dumps(payload))["path"] == str(entry.path)


def test_same_second_collisions_get_a_suffix(memory: MemoryBackup) -> None:
    first = memory.create(force=True, now=1_000.0)
    second = memory.create(force=True, now=1_000.0)

    assert first is not None and second is not None
    assert first.name.endswith("-manual.db")
    assert second.name.endswith("-manual-2.db")
    assert [entry.name for entry in memory.entries()] == [second.name, first.name]


def test_restore_to_an_explicit_target(memory: MemoryBackup, tmp_path: Path) -> None:
    entry = memory.create(force=True, now=1_000.0)
    assert entry is not None
    target = tmp_path / "restored" / "copy.db"

    restored = memory.restore(entry.name, target=target)

    assert restored == target
    assert _rows(target) == ["she remembered the rain"]
    assert _rows(memory.db_path) == ["she remembered the rain"]
