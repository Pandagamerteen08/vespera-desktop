"""500 ms named-pipe heartbeat shared by the core and the watchdog service.

Two pieces live here:

``HeartbeatMonitor``
    Pure, clock-injectable liveness tracker. It trips **once** per outage,
    re-arms on recovery, and exposes a diagnostics snapshot for the avatar's
    right-click panel. Fully testable off Windows.

``NamedPipeServer`` / ``NamedPipeClient``
    Thin ``CreateNamedPipeW`` / ``CreateFileW`` wrappers. They raise ``OSError``
    immediately on non-Windows hosts so importing this module is always safe.

Wire format: one ASCII JSON object per line, terminated with ``\\n``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

PIPE_NAME = r"\\.\pipe\VesperaCoreHeartbeat"
BEAT_INTERVAL_S = 0.5
MAX_MISSED_BEATS = 3
PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 4096
VALID_STATES = frozenset({"alive", "degraded", "stopping"})


@dataclass(frozen=True, slots=True)
class Heartbeat:
    """A single liveness frame."""

    source: str
    seq: int
    pid: int = 0
    state: str = "alive"
    wall_ts: float = field(default_factory=time.time)
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.source:
            raise ValueError("heartbeat source must be non-empty")
        if self.seq < 0:
            raise ValueError("heartbeat seq must be >= 0")
        if self.state not in VALID_STATES:
            raise ValueError(f"invalid heartbeat state: {self.state!r}")


def encode_beat(beat: Heartbeat) -> bytes:
    """Serialise ``beat`` as a single newline-terminated ASCII JSON frame."""

    payload: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "source": beat.source,
        "seq": int(beat.seq),
        "pid": int(beat.pid),
        "state": beat.state,
        "ts": float(beat.wall_ts),
    }
    if beat.detail:
        payload["detail"] = dict(beat.detail)
    frame = json.dumps(payload, separators=(",", ":"), ensure_ascii=True, sort_keys=True)
    encoded = frame.encode("ascii")
    if len(encoded) > MAX_FRAME_BYTES:
        raise ValueError(f"heartbeat frame exceeds {MAX_FRAME_BYTES} bytes")
    return encoded + b"\n"


def decode_beat(frame: bytes | str) -> Heartbeat:
    """Parse one frame. Raises :class:`ValueError` for malformed input."""

    if isinstance(frame, bytes):
        if len(frame) > MAX_FRAME_BYTES + 1:
            raise ValueError("heartbeat frame too large")
        try:
            text = frame.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError("heartbeat frame is not ASCII") from exc
    else:
        text = frame
    text = text.strip()
    if not text:
        raise ValueError("empty heartbeat frame")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed heartbeat JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("heartbeat frame must be a JSON object")
    if data.get("v") != PROTOCOL_VERSION:
        raise ValueError(f"unsupported heartbeat protocol version: {data.get('v')!r}")
    source = data.get("source")
    if not isinstance(source, str) or not source:
        raise ValueError("heartbeat frame is missing 'source'")
    seq = data.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise ValueError("heartbeat frame has an invalid 'seq'")
    pid = data.get("pid", 0)
    if not isinstance(pid, int) or isinstance(pid, bool):
        raise ValueError("heartbeat frame has an invalid 'pid'")
    state = data.get("state", "alive")
    if state not in VALID_STATES:
        raise ValueError(f"heartbeat frame has an invalid state: {state!r}")
    ts = data.get("ts", 0.0)
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        raise ValueError("heartbeat frame has an invalid 'ts'")
    detail = data.get("detail", {})
    if not isinstance(detail, dict):
        raise ValueError("heartbeat frame 'detail' must be an object")
    try:
        return Heartbeat(
            source=source,
            seq=seq,
            pid=pid,
            state=state,
            wall_ts=float(ts),
            detail=detail,
        )
    except ValueError as exc:
        raise ValueError(f"invalid heartbeat: {exc}") from exc


@dataclass(frozen=True, slots=True)
class LostHeartbeat:
    source: str
    silence_s: float
    missed_beats: int
    last_seq: int


@dataclass(frozen=True, slots=True)
class SourceStatus:
    source: str
    alive: bool
    tripped: bool
    silence_s: float
    missed_beats: int
    beats: int
    last_seq: int


@dataclass(frozen=True, slots=True)
class BeatResult:
    accepted: bool
    recovered: bool
    source: str
    seq: int


@dataclass(slots=True)
class _Track:
    last_mono: float
    last_wall: float
    last_seq: int = 0
    beats: int = 0
    duplicates: int = 0
    tripped: bool = False


class HeartbeatMonitor:
    """Liveness tracker with a "trip once, re-arm on beat" policy."""

    def __init__(
        self,
        *,
        interval_s: float = BEAT_INTERVAL_S,
        max_missed: int = MAX_MISSED_BEATS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be positive")
        if max_missed < 1:
            raise ValueError("max_missed must be >= 1")
        self._interval_s = float(interval_s)
        self._max_missed = int(max_missed)
        self._clock = clock
        self._tracks: dict[str, _Track] = {}
        self._lost_events = 0
        self._stopped = False

    # -- configuration ------------------------------------------------------
    @property
    def interval_s(self) -> float:
        return self._interval_s

    @property
    def timeout_s(self) -> float:
        """Silence after which a source is considered dead."""

        return self._interval_s * self._max_missed

    @property
    def lost_events(self) -> int:
        return self._lost_events

    # -- tracking -----------------------------------------------------------
    def register(self, source: str, *, now: float | None = None) -> None:
        """Start (or restart) tracking ``source`` without counting a beat."""

        if not source:
            raise ValueError("source must be non-empty")
        stamp = self._clock() if now is None else now
        self._tracks[source] = _Track(last_mono=stamp, last_wall=time.time())

    def beat(
        self,
        source: Heartbeat | str,
        *,
        seq: int | None = None,
        now: float | None = None,
        detail: dict[str, Any] | None = None,
    ) -> BeatResult:
        """Record a beat, creating the track on first sight.

        A repeated or older sequence number is rejected (``accepted=False``) but
        still proves the process is alive, so it clears a tripped track.
        """

        if isinstance(source, Heartbeat):
            name = source.source
            seq_num = source.seq
        else:
            name = source
            seq_num = 0 if seq is None else int(seq)
        stamp = self._clock() if now is None else now
        track = self._tracks.get(name)
        if track is None:
            track = _Track(last_mono=stamp, last_wall=time.time(), last_seq=-1)
            self._tracks[name] = track
        accepted = seq_num > track.last_seq
        if accepted:
            track.last_seq = seq_num
            track.beats += 1
        else:
            track.duplicates += 1
        recovered = track.tripped
        track.tripped = False
        track.last_mono = stamp
        track.last_wall = time.time()
        if recovered:
            log.info("heartbeat recovered for %s after silence", name)
        if detail is not None:
            log.debug("heartbeat detail from %s: %s", name, detail)
        return BeatResult(accepted=accepted, recovered=recovered, source=name, seq=seq_num)

    def poll(self, *, now: float | None = None) -> tuple[LostHeartbeat, ...]:
        """Return newly-lost sources. Each outage is reported at most once."""

        stamp = self._clock() if now is None else now
        lost: list[LostHeartbeat] = []
        for name, track in self._tracks.items():
            silence = max(0.0, stamp - track.last_mono)
            if track.tripped or silence < self.timeout_s:
                continue
            track.tripped = True
            self._lost_events += 1
            missed = max(1, int(silence // self._interval_s))
            lost.append(
                LostHeartbeat(
                    source=name,
                    silence_s=round(silence, 3),
                    missed_beats=missed,
                    last_seq=track.last_seq,
                )
            )
            log.warning(
                "heartbeat lost for %s (%.2fs silence, %d missed beats)",
                name,
                silence,
                missed,
            )
        return tuple(lost)

    def status(self, *, now: float | None = None) -> dict[str, SourceStatus]:
        stamp = self._clock() if now is None else now
        snapshot: dict[str, SourceStatus] = {}
        for name, track in self._tracks.items():
            silence = max(0.0, stamp - track.last_mono)
            timeout = self.timeout_s
            snapshot[name] = SourceStatus(
                source=name,
                alive=(not track.tripped) and silence < timeout,
                tripped=track.tripped,
                silence_s=round(silence, 3),
                missed_beats=max(0, int(silence // self._interval_s)),
                beats=track.beats,
                last_seq=track.last_seq,
            )
        return snapshot

    def forget(self, source: str) -> None:
        self._tracks.pop(source, None)

    def reset(self) -> None:
        self._tracks.clear()
        self._lost_events = 0
        self._stopped = False

    # -- async loop ---------------------------------------------------------
    def request_stop(self) -> None:
        self._stopped = True

    async def run(
        self,
        on_lost: Callable[[Iterable[LostHeartbeat]], Any] | None = None,
        *,
        poll_interval_s: float = 0.1,
    ) -> None:
        """Poll forever until cancelled or :meth:`request_stop` is called."""

        if poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be positive")
        self._stopped = False
        while not self._stopped:
            lost = self.poll()
            if lost and on_lost is not None:
                result = on_lost(lost)
                if asyncio.iscoroutine(result):
                    await result
            await asyncio.sleep(poll_interval_s)


# ---------------------------------------------------------------------------
# Windows named pipes
# ---------------------------------------------------------------------------
def _require_windows() -> None:
    if os.name != "nt":  # pragma: no cover - exercised as the fallback test
        raise OSError(
            "Windows named pipes are unavailable on this platform; "
            "Vespera heartbeats require Windows 11."
        )


if os.name == "nt":  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _PIPE_ACCESS_DUPLEX = 0x00000003
    _PIPE_TYPE_BYTE = 0x00000000
    _PIPE_READMODE_BYTE = 0x00000000
    _PIPE_WAIT = 0x00000000
    _PIPE_UNLIMITED_INSTANCES = 255
    _ERROR_PIPE_CONNECTED = 535

    _kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    _kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    _kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


class NamedPipeServer:
    """Blocking named-pipe server; wraps calls in ``asyncio.to_thread``."""

    def __init__(
        self,
        pipe_name: str = PIPE_NAME,
        *,
        buffer_size: int = MAX_FRAME_BYTES,
        instances: int = 8,
    ) -> None:
        _require_windows()
        self.pipe_name = pipe_name
        self.buffer_size = int(buffer_size)
        self.instances = int(instances)
        self._handle: Any = None

    def create(self) -> None:  # pragma: no cover - Windows only
        handle = _kernel32.CreateNamedPipeW(
            self.pipe_name,
            _PIPE_ACCESS_DUPLEX,
            _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT,
            self.instances,
            self.buffer_size,
            self.buffer_size,
            0,
            None,
        )
        if handle in (None, _INVALID_HANDLE_VALUE):
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle

    def accept(self) -> bool:  # pragma: no cover - Windows only
        if self._handle is None:
            self.create()
        if not _kernel32.ConnectNamedPipe(self._handle, None):
            error = ctypes.get_last_error()
            if error != _ERROR_PIPE_CONNECTED:
                raise ctypes.WinError(error)
        return True

    def read_frame(self, *, max_bytes: int | None = None) -> bytes:  # pragma: no cover
        """Read a newline-terminated frame from the connected client."""

        if self._handle is None:
            raise OSError("pipe is not connected")
        limit = int(max_bytes or self.buffer_size)
        chunks: list[bytes] = []
        total = 0
        while total < limit:
            buffer = ctypes.create_string_buffer(limit - total)
            read = wintypes.DWORD(0)
            if not _kernel32.ReadFile(
                self._handle, buffer, limit - total, ctypes.byref(read), None
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if read.value == 0:
                break
            chunks.append(buffer.raw[: read.value])
            total += read.value
            if b"\n" in chunks[-1]:
                break
        frame = b"".join(chunks)
        if not frame:
            raise OSError("heartbeat pipe closed")
        return frame

    def write_frame(self, frame: bytes) -> int:  # pragma: no cover - Windows only
        if self._handle is None:
            raise OSError("pipe is not connected")
        written = wintypes.DWORD(0)
        if not _kernel32.WriteFile(self._handle, frame, len(frame), ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(written.value)

    def disconnect(self) -> None:  # pragma: no cover - Windows only
        if self._handle is not None:
            _kernel32.DisconnectNamedPipe(self._handle)

    def close(self) -> None:  # pragma: no cover - Windows only
        if self._handle is not None:
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    async def serve(
        self,
        on_frame: Callable[[bytes], Any],
        *,
        stop: asyncio.Event | None = None,
        read_timeout_s: float = 1.0,
    ) -> None:  # pragma: no cover - Windows only
        """Accept heartbeat frames until ``stop`` is set."""

        while stop is None or not stop.is_set():
            try:
                await asyncio.to_thread(self.accept)
                while stop is None or not stop.is_set():
                    try:
                        frame = await asyncio.wait_for(
                            asyncio.to_thread(self.read_frame), read_timeout_s
                        )
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    result = on_frame(frame)
                    if asyncio.iscoroutine(result):
                        await result
            finally:
                self.disconnect()
                # A fresh instance is required for every subsequent connection.
                self.close()
                if stop is None or not stop.is_set():
                    self.create()

    def __enter__(self) -> NamedPipeServer:
        self.create()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class NamedPipeClient:
    """Heartbeat client used by the core process."""

    def __init__(
        self,
        pipe_name: str = PIPE_NAME,
        *,
        connect_timeout_ms: int = 500,
    ) -> None:
        _require_windows()
        self.pipe_name = pipe_name
        self.connect_timeout_ms = int(connect_timeout_ms)
        self._handle: Any = None

    def connect(self) -> bool:  # pragma: no cover - Windows only
        handle = _kernel32.CreateFileW(
            self.pipe_name,
            0x40000000,  # GENERIC_WRITE
            0,
            None,
            3,  # OPEN_EXISTING
            0,
            None,
        )
        if handle in (None, _INVALID_HANDLE_VALUE):
            raise OSError(
                f"could not connect to {self.pipe_name}: "
                f"Windows error {ctypes.get_last_error()}"
            )
        self._handle = handle
        return True

    def send(self, frame: bytes) -> int:  # pragma: no cover - Windows only
        if self._handle is None:
            raise OSError("heartbeat pipe is not connected")
        written = wintypes.DWORD(0)
        if not _kernel32.WriteFile(self._handle, frame, len(frame), ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(written.value)

    def close(self) -> None:  # pragma: no cover - Windows only
        if self._handle is not None:
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> NamedPipeClient:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def beat(self, source: str, seq: int, **detail: Any) -> int:  # pragma: no cover
        return self.send(encode_beat(Heartbeat(source=source, seq=seq, detail=detail)))
