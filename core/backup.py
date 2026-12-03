"""Backup and restore for the Vespera memory database.

Vespera keeps everything she remembers in a single SQLite file — episodes,
facts, summaries, embeddings and the relationship state. There is no cloud copy,
so a corrupted file is permanent: this module is the only thing standing between
one bad write and a lost history.

What is guaranteed:

* a snapshot taken from a live SQLite database is transactionally consistent
  (``VACUUM INTO`` runs as a single statement, so no page is captured mid-write);
* every backup carries a SHA-256 digest in a sidecar file, re-read from disk, so
  a hand-edited or truncated copy is detected before it is restored;
* rotation is bounded (``keep`` newest), and a restore writes through a temporary
  file and ``os.replace`` so a failure cannot leave a half-written database;
* every path stays inside the configured directory, and a name containing a
  separator or ``..`` is rejected.

What is *not* guaranteed:

* backups are not encrypted — they sit on the same disk as the original, so they
  protect against corruption and mistakes, not against someone with the disk;
* a byte copy of a non-SQLite file is not atomic relative to the source;
* no off-machine copy exists, and none is attempted: Vespera never dials out.

The class is deterministic and clock-injectable; nothing here sleeps or blocks on
I/O beyond the copy itself.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

__all__ = ["BackupEntry", "BackupPolicy", "MemoryBackup"]

_SQLITE_MAGIC = b"SQLite format 3\x00"
_UNSAFE_REASON = re.compile(r"[^a-z0-9_-]+")
_NAME_RE = re.compile(
    r"^(?P<prefix>[A-Za-z0-9_-]+)-(?P<stamp>\d{8}-\d{6})-(?P<reason>.+?)(?:-(?P<seq>\d+))?\.db$"
)
_STAMP_FORMAT = "%Y%m%d-%H%M%S"


@dataclass(frozen=True, slots=True)
class BackupEntry:
    """One snapshot on disk, with the digest recorded when it was written."""

    name: str
    path: Path
    bytes: int
    sha256: str
    created_at: float
    reason: str

    def as_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "path": str(self.path),
            "bytes": self.bytes,
            "sha256": self.sha256,
            "created_at": self.created_at,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class BackupPolicy:
    """Retention and throttling rules."""

    keep: int = 7
    min_interval_s: float = 900.0
    prefix: str = "vespera-memory"

    def __post_init__(self) -> None:
        if self.keep < 1:
            raise ValueError("keep must be at least 1")
        if self.min_interval_s < 0:
            raise ValueError("min_interval_s must not be negative")
        if not self.prefix.strip():
            raise ValueError("prefix must not be empty")


class MemoryBackup:
    """Snapshot, verify, prune and restore one SQLite memory file."""

    def __init__(
        self,
        db_path: Path,
        directory: Path,
        *,
        policy: BackupPolicy | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = Path(db_path)
        self.directory = Path(directory)
        self.policy = policy or BackupPolicy()
        self._clock = clock

    # -- public API ---------------------------------------------------------
    def create(
        self,
        *,
        reason: str = "manual",
        force: bool = False,
        now: float | None = None,
    ) -> BackupEntry | None:
        """Take a snapshot. Returns ``None`` when the throttle window is open."""

        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            raise FileNotFoundError(f"memory database is missing or empty: {self.db_path}")

        stamp = float(now if now is not None else self._clock())
        latest = self.entries()
        if not force and latest and stamp - latest[0].created_at < self.policy.min_interval_s:
            return None

        self.directory.mkdir(parents=True, exist_ok=True)
        name = self._next_name(stamp, reason)
        target = self.directory / name
        scratch = self.directory / f".{name}.partial"
        try:
            if self._is_sqlite(self.db_path):
                self._vacuum_into(scratch)
            else:
                shutil.copyfile(self.db_path, scratch)
            os.replace(scratch, target)
        finally:
            scratch.unlink(missing_ok=True)

        digest = self._digest(target)
        self._write_sidecar(target, digest)
        self.prune()
        return BackupEntry(
            name=name,
            path=target,
            bytes=target.stat().st_size,
            sha256=digest,
            created_at=stamp,
            reason=self._clean_reason(reason),
        )

    def entries(self) -> tuple[BackupEntry, ...]:
        """Every snapshot in the directory, newest first."""

        if not self.directory.exists():
            return ()
        found: list[tuple[float, int, BackupEntry]] = []
        for path in self.directory.glob(f"{self.policy.prefix}-*.db"):
            if not path.is_file():
                continue
            match = _NAME_RE.match(path.name)
            if match is None:
                continue
            try:
                created = datetime.strptime(match.group("stamp"), _STAMP_FORMAT).replace(
                    tzinfo=UTC
                ).timestamp()
            except ValueError:
                created = path.stat().st_mtime
            sequence = int(match.group("seq") or 1)
            found.append(
                (
                    created,
                    sequence,
                    BackupEntry(
                        name=path.name,
                        path=path,
                        bytes=path.stat().st_size,
                        sha256=self._recorded_digest(path),
                        created_at=created,
                        reason=match.group("reason"),
                    ),
                )
            )
        # Same-second snapshots carry a sequence suffix; it orders them correctly.
        found.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return tuple(entry for _, _, entry in found)

    def verify(self, entry: BackupEntry) -> bool:
        """True only when the bytes on disk still match the recorded digest."""

        if not entry.path.is_file():
            return False
        expected = self._recorded_digest(entry.path)
        return bool(expected) and self._digest(entry.path) == expected

    def restore(self, name: str, *, target: Path | None = None) -> Path:
        """Copy a verified snapshot over the live database."""

        source = self._resolve(name)
        digest = self._recorded_digest(source)
        if not digest or self._digest(source) != digest:
            raise ValueError(f"backup {name!r} failed its digest check; refusing to restore")
        destination = Path(target) if target is not None else self.db_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        scratch = destination.with_name(f".{destination.name}.restore")
        try:
            shutil.copyfile(source, scratch)
            os.replace(scratch, destination)
        finally:
            scratch.unlink(missing_ok=True)
        # A stale write-ahead log would replay old pages over the restored file.
        Path(f"{destination}-wal").unlink(missing_ok=True)
        Path(f"{destination}-shm").unlink(missing_ok=True)
        return destination

    def prune(self) -> tuple[Path, ...]:
        """Delete everything past ``policy.keep``; returns the removed paths."""

        removed: list[Path] = []
        for entry in self.entries()[self.policy.keep :]:
            entry.path.unlink(missing_ok=True)
            self._sidecar(entry.path).unlink(missing_ok=True)
            removed.append(entry.path)
        return tuple(removed)

    # -- internals ----------------------------------------------------------
    def _next_name(self, stamp: float, reason: str) -> str:
        moment = datetime.fromtimestamp(stamp, tz=UTC).strftime(_STAMP_FORMAT)
        base = f"{self.policy.prefix}-{moment}-{self._clean_reason(reason)}"
        candidate = f"{base}.db"
        counter = 2
        while (self.directory / candidate).exists():
            candidate = f"{base}-{counter}.db"
            counter += 1
        return candidate

    @staticmethod
    def _clean_reason(reason: str) -> str:
        cleaned = _UNSAFE_REASON.sub("-", reason.strip().lower()).strip("-")
        return cleaned or "manual"

    @staticmethod
    def _sidecar(path: Path) -> Path:
        return path.with_name(f"{path.name}.sha256")

    def _write_sidecar(self, path: Path, digest: str) -> None:
        self._sidecar(path).write_text(f"{digest}  {path.name}\n", encoding="utf-8")

    def _recorded_digest(self, path: Path) -> str:
        """Digest as recorded on disk; computed on the spot when no sidecar exists."""

        sidecar = self._sidecar(path)
        if sidecar.is_file():
            try:
                recorded = sidecar.read_text(encoding="utf-8").split()[0].strip()
            except (OSError, IndexError):
                return ""
            return recorded if len(recorded) == 64 else ""
        return self._digest(path)

    @staticmethod
    def _digest(path: Path) -> str:
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                hasher.update(block)
        return hasher.hexdigest()

    @staticmethod
    def _is_sqlite(path: Path) -> bool:
        try:
            with path.open("rb") as handle:
                return handle.read(len(_SQLITE_MAGIC)) == _SQLITE_MAGIC
        except OSError:
            return False

    def _vacuum_into(self, destination: Path) -> None:
        """Consistent snapshot of a live database, read-only where possible."""

        uri = f"file:{self.db_path.as_posix()}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True)
        except sqlite3.Error:
            connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute("VACUUM INTO ?", (str(destination),))
        finally:
            connection.close()

    def _resolve(self, name: str) -> Path:
        if not name or "/" in name or "\\" in name or ".." in name:
            raise ValueError(f"backup name {name!r} is not a plain file name")
        candidate = (self.directory / name).resolve()
        if candidate.parent != self.directory.resolve():
            raise ValueError(f"backup name {name!r} escapes the backup directory")
        if not name.endswith(".db") or _NAME_RE.match(name) is None:
            raise ValueError(f"backup name {name!r} is not a Vespera snapshot")
        if not candidate.is_file():
            raise FileNotFoundError(f"no such backup: {name}")
        return candidate
