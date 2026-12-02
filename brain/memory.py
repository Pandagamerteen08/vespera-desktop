"""Episodic + semantic long-term memory on local SQLite with a vector index.

Why SQLite and not a vector database: the whole corpus is one person's
conversation history — thousands to low hundreds of thousands of turns — so a
brute-force cosine scan in memory is faster than any networked store and keeps
the 100% local promise with zero extra services.

Embeddings default to :class:`HashedEmbedder`, a deterministic hashed
bag-of-words model that needs no model file and works in tests. The production
path swaps in the multilingual MiniLM ONNX embedder behind the same protocol.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from array import array
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    importance REAL NOT NULL DEFAULT 0.5,
    summary_id INTEGER,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_episodes_ts ON episodes(ts DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_summary ON episodes(summary_id);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    subject TEXT NOT NULL DEFAULT 'user',
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    source_episode_id INTEGER,
    UNIQUE(subject, predicate, object)
);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    covers_from REAL,
    covers_to REAL,
    text TEXT NOT NULL,
    episodes INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS vectors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_kind TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    dim INTEGER NOT NULL,
    data BLOB NOT NULL,
    UNIQUE(owner_kind, owner_id)
);
CREATE INDEX IF NOT EXISTS idx_vectors_owner ON vectors(owner_kind, owner_id);
"""

_WORD_RE = re.compile(r"[\w\u3040-\u30ff\u4e00-\u9fff']+", re.UNICODE)


class Embedder(Protocol):
    dim: int

    def embed(self, text: str) -> tuple[float, ...]: ...


class HashedEmbedder:
    """Deterministic, dependency-free hashed bag-of-words embedder.

    Word unigrams plus character trigrams, signed hashing into ``dim`` buckets,
    L2-normalised. Good enough to separate "my sister visited" from "the GPU is
    overheating" while being instant and stable across runs.
    """

    def __init__(self, dim: int = 256) -> None:
        if dim < 8:
            raise ValueError("dim must be >= 8")
        self.dim = dim
        self._cache: dict[str, tuple[float, ...]] = {}

    def _tokens(self, text: str) -> list[str]:
        tokens = [match.group(0).lower() for match in _WORD_RE.finditer(text or "")]
        grams: list[str] = []
        for token in tokens:
            if len(token) > 3:
                grams.extend(token[index : index + 3] for index in range(len(token) - 2))
        return tokens + grams

    def embed(self, text: str) -> tuple[float, ...]:
        cached = self._cache.get(text)
        if cached is not None:
            return cached
        vector = [0.0] * self.dim
        for token in self._tokens(text):
            digest = 0
            for char in token:
                digest = (digest * 131 + ord(char)) & 0xFFFFFFFF
            bucket = digest % self.dim
            sign = 1.0 if (digest >> 31) & 1 else -1.0
            vector[bucket] += sign
        norm = math.sqrt(sum(value * value for value in vector))
        if norm > 0:
            vector = [value / norm for value in vector]
        result = tuple(vector)
        if len(self._cache) < 512:
            self._cache[text] = result
        return result


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def pack_vector(vector: Sequence[float]) -> bytes:
    values = array("f", (float(v) for v in vector))
    return values.tobytes()


def unpack_vector(blob: bytes) -> tuple[float, ...]:
    values = array("f")
    values.frombytes(blob)
    return tuple(values.tolist())


@dataclass(frozen=True, slots=True)
class Episode:
    id: int
    ts: float
    role: str
    text: str
    session_id: str
    importance: float
    summary_id: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "role": self.role,
            "text": self.text,
            "session_id": self.session_id,
            "importance": self.importance,
            "summary_id": self.summary_id,
        }


@dataclass(frozen=True, slots=True)
class Fact:
    id: int
    ts: float
    subject: str
    predicate: str
    object: str
    confidence: float


@dataclass(frozen=True, slots=True)
class RecallHit:
    kind: str  # "episode" | "fact" | "summary"
    id: int
    text: str
    score: float
    ts: float


class MemoryStore:
    """Thread-safe SQLite-backed episodic, semantic and vector memory."""

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        embedder: Embedder | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = str(path)
        self.embedder = embedder or HashedEmbedder()
        self._clock = clock
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._set_meta("schema_version", str(SCHEMA_VERSION))
        self._conn.commit()
        self._vectors: dict[tuple[str, int], tuple[float, ...]] = {}
        self._load_vectors()

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def meta(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        """Persist a small piece of state (relationship snapshot, boot id, ...)."""

        self._set_meta(key, value)
        self._conn.commit()

    def _load_vectors(self) -> None:
        self._vectors.clear()
        for row in self._conn.execute("SELECT owner_kind, owner_id, data FROM vectors"):
            self._vectors[(row["owner_kind"], int(row["owner_id"]))] = unpack_vector(row["data"])

    # -- writes -------------------------------------------------------------
    def add_episode(
        self,
        role: str,
        text: str,
        *,
        importance: float = 0.5,
        session_id: str = "",
        meta: dict[str, Any] | None = None,
        now: float | None = None,
        embed: bool = True,
    ) -> int:
        if role not in {"user", "assistant", "system", "observation"}:
            raise ValueError(f"invalid episode role {role!r}")
        if not str(text).strip():
            raise ValueError("episode text must not be empty")
        timestamp = self._clock() if now is None else float(now)
        cursor = self._conn.execute(
            "INSERT INTO episodes(ts, role, text, session_id, importance, meta) "
            "VALUES(?,?,?,?,?,?)",
            (
                timestamp,
                role,
                str(text),
                session_id,
                min(1.0, max(0.0, float(importance))),
                json.dumps(meta or {}, ensure_ascii=False),
            ),
        )
        episode_id = int(cursor.lastrowid or 0)
        if embed:
            self._store_vector("episode", episode_id, self.embedder.embed(str(text)))
        self._conn.commit()
        return episode_id

    def add_fact(
        self,
        predicate: str,
        obj: str,
        *,
        subject: str = "user",
        confidence: float = 0.7,
        source_episode_id: int | None = None,
        now: float | None = None,
    ) -> int:
        timestamp = self._clock() if now is None else float(now)
        self._conn.execute(
            "INSERT INTO facts(ts, subject, predicate, object, confidence, source_episode_id) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(subject, predicate, object) DO UPDATE SET "
            "confidence=excluded.confidence, ts=excluded.ts",
            (
                timestamp,
                subject,
                predicate,
                obj,
                min(1.0, max(0.0, confidence)),
                source_episode_id,
            ),
        )
        row = self._conn.execute(
            "SELECT id FROM facts WHERE subject=? AND predicate=? AND object=?",
            (subject, predicate, obj),
        ).fetchone()
        fact_id = int(row["id"])
        self._store_vector("fact", fact_id, self.embedder.embed(f"{predicate} {obj}"))
        self._conn.commit()
        return fact_id

    def add_summary(
        self,
        text: str,
        *,
        covers_from: float | None,
        covers_to: float | None,
        episodes: int,
        now: float | None = None,
    ) -> int:
        timestamp = self._clock() if now is None else float(now)
        cursor = self._conn.execute(
            "INSERT INTO summaries(ts, covers_from, covers_to, text, episodes) VALUES(?,?,?,?,?)",
            (timestamp, covers_from, covers_to, text, episodes),
        )
        summary_id = int(cursor.lastrowid or 0)
        self._store_vector("summary", summary_id, self.embedder.embed(text))
        self._conn.commit()
        return summary_id

    def attach_to_summary(self, episode_ids: Iterable[int], summary_id: int) -> int:
        ids = [int(item) for item in episode_ids]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cursor = self._conn.execute(
            f"UPDATE episodes SET summary_id=? WHERE id IN ({placeholders})",
            (summary_id, *ids),
        )
        self._conn.commit()
        return int(cursor.rowcount or 0)

    def _store_vector(self, kind: str, owner_id: int, vector: Sequence[float]) -> None:
        payload = pack_vector(vector)
        self._conn.execute(
            "INSERT INTO vectors(owner_kind, owner_id, dim, data) VALUES(?,?,?,?) "
            "ON CONFLICT(owner_kind, owner_id) DO UPDATE SET dim=excluded.dim, data=excluded.data",
            (kind, owner_id, len(vector), payload),
        )
        self._vectors[(kind, owner_id)] = tuple(float(v) for v in vector)

    # -- reads --------------------------------------------------------------
    def recent_episodes(self, limit: int = 20, *, session_id: str | None = None) -> list[Episode]:
        if session_id is None:
            rows = self._conn.execute(
                "SELECT * FROM episodes ORDER BY ts DESC, id DESC LIMIT ?", (max(1, limit),)
            )
        else:
            rows = self._conn.execute(
                "SELECT * FROM episodes WHERE session_id=? ORDER BY ts DESC, id DESC LIMIT ?",
                (session_id, max(1, limit)),
            )
        return [self._episode_from_row(row) for row in rows]

    def unsummarized_episodes(self, limit: int = 40, *, min_count: int = 8) -> list[Episode]:
        rows = self._conn.execute(
            "SELECT * FROM episodes WHERE summary_id IS NULL ORDER BY ts ASC, id ASC LIMIT ?",
            (max(1, limit),),
        ).fetchall()
        if len(rows) < min_count:
            return []
        return [self._episode_from_row(row) for row in rows]

    def _episode_from_row(self, row: sqlite3.Row) -> Episode:
        return Episode(
            id=int(row["id"]),
            ts=float(row["ts"]),
            role=str(row["role"]),
            text=str(row["text"]),
            session_id=str(row["session_id"]),
            importance=float(row["importance"]),
            summary_id=(int(row["summary_id"]) if row["summary_id"] is not None else None),
        )

    def facts(self, limit: int = 50) -> list[Fact]:
        rows = self._conn.execute(
            "SELECT * FROM facts ORDER BY confidence DESC, ts DESC LIMIT ?", (max(1, limit),)
        ).fetchall()
        return [
            Fact(
                id=int(row["id"]),
                ts=float(row["ts"]),
                subject=str(row["subject"]),
                predicate=str(row["predicate"]),
                object=str(row["object"]),
                confidence=float(row["confidence"]),
            )
            for row in rows
        ]

    def summaries(self, limit: int = 10) -> list[tuple[int, str, float]]:
        rows = self._conn.execute(
            "SELECT id, text, ts FROM summaries ORDER BY ts DESC LIMIT ?", (max(1, limit),)
        ).fetchall()
        return [(int(row["id"]), str(row["text"]), float(row["ts"])) for row in rows]

    def recall(self, query: str, *, k: int = 5, min_score: float = 0.05) -> list[RecallHit]:
        """Cosine search across episodes, facts and summaries."""

        if not query.strip():
            return []
        vector = self.embedder.embed(query)
        hits: list[RecallHit] = []
        texts: dict[tuple[str, int], tuple[str, float]] = {}

        for row in self._conn.execute("SELECT id, text, ts FROM episodes"):
            texts[("episode", int(row["id"]))] = (str(row["text"]), float(row["ts"]))
        for row in self._conn.execute("SELECT id, predicate, object, ts FROM facts"):
            texts[("fact", int(row["id"]))] = (
                f"{row['predicate']}: {row['object']}",
                float(row["ts"]),
            )
        for row in self._conn.execute("SELECT id, text, ts FROM summaries"):
            texts[("summary", int(row["id"]))] = (str(row["text"]), float(row["ts"]))

        for key, stored in self._vectors.items():
            if key not in texts:
                continue
            score = cosine(vector, stored)
            if score < min_score:
                continue
            text, ts = texts[key]
            hits.append(RecallHit(kind=key[0], id=key[1], text=text, score=round(score, 4), ts=ts))
        hits.sort(key=lambda hit: (-hit.score, -hit.ts))
        return hits[: max(1, k)]

    def search_text(self, query: str, *, limit: int = 20) -> list[Episode]:
        pattern = f"%{query.replace('%', '').replace('_', '')}%"
        rows = self._conn.execute(
            "SELECT * FROM episodes WHERE text LIKE ? ORDER BY ts DESC LIMIT ?",
            (pattern, max(1, limit)),
        )
        return [self._episode_from_row(row) for row in rows]

    def count(self, table: str = "episodes") -> int:
        if table not in {"episodes", "facts", "summaries", "vectors"}:
            raise ValueError(f"unknown table {table!r}")
        row = self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
        return int(row["n"])

    # -- maintenance --------------------------------------------------------
    def prune_episodes(self, *, keep_days: float = 180, now: float | None = None) -> int:
        moment = self._clock() if now is None else float(now)
        cutoff = moment - keep_days * 86_400
        rows = self._conn.execute(
            "SELECT id FROM episodes WHERE ts < ? AND summary_id IS NOT NULL", (cutoff,)
        ).fetchall()
        ids = [int(row["id"]) for row in rows]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute(f"DELETE FROM episodes WHERE id IN ({placeholders})", ids)
        self._conn.execute(
            f"DELETE FROM vectors WHERE owner_kind='episode' AND owner_id IN ({placeholders})",
            ids,
        )
        for episode_id in ids:
            self._vectors.pop(("episode", episode_id), None)
        self._conn.commit()
        return len(ids)

    def stats(self) -> dict[str, Any]:
        return {
            "episodes": self.count("episodes"),
            "summaries": self.count("summaries"),
            "facts": self.count("facts"),
            "vectors": self.count("vectors"),
            "embedding_dim": self.embedder.dim,
            "path": self.path,
        }
