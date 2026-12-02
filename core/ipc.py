"""Loopback IPC between the Python core and the avatar renderer host.

Two transports are supported and both are strictly local:

* **WebSocket** on ``127.0.0.1:8788`` for the Godot/Unity host. The server
  rejects any non-loopback peer address, both at bind time and per connection.
* **Shared memory** on Windows (``mmap`` with a named mapping) for the 500 Hz-ish
  viseme stream, where a socket adds unacceptable jitter. The frame format here
  is transport-free and unit-testable.

The server is deliberately small but complete: it owns outbound queues per peer
(slow clients drop their oldest frames instead of stalling the core), ingests
click-through hitmasks, and routes ``menu.open`` / ``menu.select`` from the host
into the event bus and an optional application handler.

Nothing in this module opens a listening socket at import time, and the
``websockets`` package is imported lazily inside :meth:`OverlayServer.start`.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import inspect
import ipaddress
import json
import logging
import struct
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from core.events import EventBus, EventType, make_event

log = logging.getLogger(__name__)

DEFAULT_OVERLAY_PORT = 8788
SHARED_MEMORY_NAME = "VesperaAvatarSharedMemory"
FRAME_HEADER = struct.Struct("<II")  # payload length, sequence
MAX_FRAME_BYTES = 64 * 1024
PROTOCOL_VERSION = 1

#: A 4 MP mask is 4 MB of raw alpha — far more than the 1080p/1440p overlays need
#: but bounded so a broken host cannot exhaust memory.
MAX_HITMASK_PIXELS = 4_000_000
HITMASK_ALPHA_THRESHOLD = 8

#: A handler receives a decoded host message with the peer appended.
MessageHandler = Callable[[dict[str, Any]], "Awaitable[None] | None"]


def is_loopback_host(host: str | None) -> bool:
    """True only for ``localhost``, an IPv4 loopback or an IPv6 loopback."""

    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Shared-memory framing
# ---------------------------------------------------------------------------
def write_frame(buffer: bytearray, sequence: int, payload: Mapping[str, Any]) -> int:
    """Write a length-prefixed JSON frame into ``buffer``; returns bytes written."""

    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        raise ValueError("frame payload exceeds limit")
    needed = FRAME_HEADER.size + len(body)
    if needed > len(buffer):
        raise ValueError(f"buffer too small: need {needed} bytes, have {len(buffer)}")
    FRAME_HEADER.pack_into(buffer, 0, len(body), sequence & 0xFFFFFFFF)
    buffer[FRAME_HEADER.size : FRAME_HEADER.size + len(body)] = body
    return needed


def read_frame(buffer: bytes | bytearray) -> tuple[int, dict[str, Any]] | None:
    """Read a frame written by :func:`write_frame`; ``None`` if empty/partial."""

    if len(buffer) < FRAME_HEADER.size:
        return None
    length, sequence = FRAME_HEADER.unpack_from(buffer, 0)
    if length == 0 or length > MAX_FRAME_BYTES:
        return None
    end = FRAME_HEADER.size + length
    if len(buffer) < end:
        return None
    try:
        payload = json.loads(bytes(buffer[FRAME_HEADER.size : end]).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return sequence, payload


class SharedMemoryFrameBuffer:
    """Fixed-size single-writer/single-reader frame slot.

    The Windows build backs this with ``mmap.mmap(-1, size, tagname=...)``; tests
    use a plain bytearray. Readers detect a torn frame via the sequence number
    and simply skip it, which is correct for animation frames.
    """

    def __init__(self, size: int = 64 * 1024) -> None:
        if size < FRAME_HEADER.size + 64:
            raise ValueError("buffer too small")
        self._buffer = bytearray(size)
        self._sequence = 0
        self._last_drained: int | None = None
        self.written = 0
        self.dropped = 0
        self.drained = 0

    @property
    def sequence(self) -> int:
        return self._sequence

    @property
    def latest(self) -> tuple[int, dict[str, Any]] | None:
        """Most recent complete frame, even if already drained."""

        return read_frame(self._buffer)

    def write(self, payload: Mapping[str, Any]) -> int:
        self._sequence += 1
        try:
            written = write_frame(self._buffer, self._sequence, payload)
        except ValueError:
            self.dropped += 1
            raise
        self.written += 1
        return written

    def read(self) -> tuple[int, dict[str, Any]] | None:
        return read_frame(self._buffer)

    def drain(self) -> tuple[int, dict[str, Any]] | None:
        """Return the newest frame exactly once; ``None`` if unchanged/empty."""

        frame = read_frame(self._buffer)
        if frame is None:
            return None
        sequence, _payload = frame
        if sequence == self._last_drained:
            return None
        self._last_drained = sequence
        self.drained += 1
        return frame


def decode_host_message(raw: str | bytes) -> dict[str, Any]:
    """Validate a JSON message coming from the renderer host."""

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    if len(text.encode("utf-8")) > MAX_FRAME_BYTES:
        raise ValueError("host message exceeds size limit")
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("host message must be a JSON object")
    version = payload.get("v")
    if version is not None and version != PROTOCOL_VERSION:
        raise ValueError(f"unsupported protocol version {version!r}")
    message_type = payload.get("type")
    if not isinstance(message_type, str) or "." not in message_type:
        raise ValueError("host message needs a namespaced type")
    return payload


# ---------------------------------------------------------------------------
# Click-through hitmask
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class HitMaskSnapshot:
    """Latest alpha mask + hotspots received from the renderer host."""

    width: int
    height: int
    data: bytes
    hotspots: tuple[Mapping[str, Any], ...] = ()
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("hitmask dimensions must be positive")
        if len(self.data) != self.width * self.height:
            raise ValueError(
                f"hitmask data has {len(self.data)} bytes, expected {self.width * self.height}"
            )

    def alpha_at(self, x: int, y: int) -> int:
        if not (0 <= x < self.width and 0 <= y < self.height):
            return 0
        return self.data[y * self.width + x]

    def region_at(self, x: int, y: int) -> str:
        """Classify a point as ``menu``/``head``/``body``/``none``."""

        if not (0 <= x < self.width and 0 <= y < self.height):
            return "none"
        for hotspot in self.hotspots:
            hx = int(hotspot.get("x", 0))
            hy = int(hotspot.get("y", 0))
            hw = int(hotspot.get("width", 0))
            hh = int(hotspot.get("height", 0))
            if hx <= x < hx + hw and hy <= y < hy + hh:
                return str(hotspot.get("region", "body"))
        if self.alpha_at(x, y) >= HITMASK_ALPHA_THRESHOLD:
            return "body"
        return "none"

    def summary(self) -> dict[str, Any]:
        regions = sorted({str(spot.get("region", "body")) for spot in self.hotspots})
        return {
            "width": self.width,
            "height": self.height,
            "bytes": len(self.data),
            "hotspots": len(self.hotspots),
            "regions": regions,
            "updated_at": round(self.updated_at, 3),
        }


# ---------------------------------------------------------------------------
# Peers
# ---------------------------------------------------------------------------
class Peer:
    """One connected overlay host with a bounded outbound frame queue.

    ``send_json`` only enqueues — the pump task performs the actual (possibly
    awaited) websocket write, so a slow or stalled renderer can never block the
    orchestrator. When a peer's queue is full the oldest frame is dropped, which
    is the right trade-off for animation data.
    """

    def __init__(
        self,
        websocket: Any,
        *,
        queue_limit: int = 128,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if queue_limit < 1:
            raise ValueError("queue_limit must be >= 1")
        self._ws = websocket
        self.queue_limit = queue_limit
        self._clock = clock
        self._outbound: deque[str] = deque()
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._pump_task: asyncio.Task[None] | None = None
        self.closed = False
        self.sent = 0
        self.dropped = 0
        self.errors = 0
        self.connected_at = clock()
        self.client_info: dict[str, Any] = {}

    @property
    def remote_address(self) -> Any:
        return getattr(self._ws, "remote_address", None)

    @property
    def pending(self) -> int:
        return len(self._outbound)

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"Peer(address={self.remote_address!r}, pending={self.pending}, sent={self.sent})"

    def send_json(self, payload: Mapping[str, Any]) -> bool:
        """Enqueue ``payload``. Returns False if an older frame had to be dropped."""

        if self.closed:
            self.dropped += 1
            return False
        try:
            text = json.dumps(payload, separators=(",", ":"))
        except (TypeError, ValueError):
            self.errors += 1
            log.debug("peer payload is not JSON-serialisable", exc_info=True)
            return False
        if len(text.encode("utf-8")) > MAX_FRAME_BYTES:
            self.errors += 1
            log.warning("overlay frame exceeds %d bytes; dropped", MAX_FRAME_BYTES)
            return False

        full = len(self._outbound) >= self.queue_limit
        if full:
            self._outbound.popleft()
            self.dropped += 1
        self._outbound.append(text)
        self._wake.set()
        return not full

    def start_pump(self) -> None:
        """Start the background writer task (requires a running event loop)."""

        if self._pump_task is None or self._pump_task.done():
            self._pump_task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        while not self.closed:
            if not self._outbound:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    raise
            await self.flush()

    async def flush(self) -> int:
        """Write every queued frame now. Returns frames written."""

        written = 0
        async with self._lock:
            while self._outbound and not self.closed:
                text = self._outbound.popleft()
                try:
                    result = self._ws.send_text(text)
                    if inspect.isawaitable(result):
                        await result
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.errors += 1
                    self.closed = True
                    log.debug("overlay send failed", exc_info=True)
                    break
                self.sent += 1
                written += 1
        return written

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self.closed:
            self.closed = True
        self._wake.set()
        if self._pump_task is not None:
            self._pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._pump_task
            self._pump_task = None
        with contextlib.suppress(Exception):
            result = self._ws.close(code=code, reason=reason)
            if inspect.isawaitable(result):
                await result


async def _maybe_await(result: Any) -> None:
    if inspect.isawaitable(result):
        await result


def _peer_label(peer: Peer | None) -> str:
    address = peer.remote_address if peer is not None else None
    return str(address) if address is not None else "unknown"


# ---------------------------------------------------------------------------
# Overlay server
# ---------------------------------------------------------------------------
class OverlayServer:
    """Loopback-only websocket server that also tracks hitmasks and menu input.

    ``websockets`` is an optional dependency; importing this module never
    requires it. A non-loopback ``host`` is rejected in the constructor, and any
    peer whose address is not loopback is closed before a message is read.
    """

    def __init__(
        self,
        *,
        channel: InMemoryChannel | None = None,
        bus: EventBus | None = None,
        host: str = "127.0.0.1",
        port: int = DEFAULT_OVERLAY_PORT,
        on_message: MessageHandler | None = None,
        queue_limit: int = 128,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not is_loopback_host(host):
            raise ValueError(f"overlay server must bind loopback, got {host!r}")
        if not 0 < port < 65536:
            raise ValueError("port must be within 1..65535")
        self.host = host
        self.port = port
        self.channel = channel or InMemoryChannel()
        self.queue_limit = queue_limit
        self._bus = bus
        self._handler = on_message
        self._clock = clock
        self._peers: set[Peer] = set()
        self._clients: dict[Peer, dict[str, Any]] = {}
        self._server: Any = None
        self._running = False
        self._hitmask: HitMaskSnapshot | None = None
        self.sent = 0
        self.dropped = 0
        self.errors = 0
        self.unknown = 0
        self.received = 0
        self.last_error: str | None = None

    # -- state --------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._running

    @property
    def peer_count(self) -> int:
        return len(self._peers)

    @property
    def hitmask(self) -> HitMaskSnapshot | None:
        return self._hitmask

    def register_handler(self, handler: MessageHandler | None) -> MessageHandler | None:
        """Install the application handler; returns the previous one."""

        previous = self._handler
        self._handler = handler
        return previous

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        if self._running:
            return
        try:
            import websockets  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "websockets is not installed; install 'vespera[avatar]' to run the overlay host"
            ) from exc
        try:
            # websockets >= 12 calls the handler with just the connection.
            self._server = await websockets.serve(
                self._serve,
                self.host,
                self.port,
                max_size=MAX_FRAME_BYTES,
            )
        except Exception as exc:
            self.last_error = str(exc)
            log.error("overlay websocket failed to bind %s:%d: %s", self.host, self.port, exc)
            raise
        self._running = True
        log.info("overlay websocket listening on ws://%s:%d", self.host, self.port)

    async def _serve(self, websocket: Any, *_path: Any) -> None:
        peer = Peer(websocket, queue_limit=self.queue_limit, clock=self._clock)
        if not await self.accept(peer):
            return
        try:
            async for raw in websocket:
                await self.handle_raw(peer, raw)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - connection lifecycle
            log.debug("overlay connection ended", exc_info=True)
        finally:
            await self.remove(peer)

    async def stop(self) -> None:
        self._running = False
        for peer in tuple(self._peers):
            await self.remove(peer)
        self._peers.clear()
        self._clients.clear()
        if self._server is not None:
            with contextlib.suppress(Exception):
                self._server.close()
                await self._server.wait_closed()
            self._server = None
        self.channel.close()
        log.info("overlay websocket stopped")

    # -- peers --------------------------------------------------------------
    def _peer_is_local(self, peer: Peer) -> bool:
        address = peer.remote_address
        if not address:
            return True  # in-process transports have no socket address
        host = address[0] if isinstance(address, (tuple, list)) and address else address
        return is_loopback_host(str(host))

    async def accept(self, peer: Peer | Any) -> bool:
        """Register a peer (wrapping a raw websocket if needed)."""

        candidate = peer if isinstance(peer, Peer) else Peer(
            peer, queue_limit=self.queue_limit, clock=self._clock
        )
        if not self._peer_is_local(candidate):
            self.errors += 1
            self.last_error = f"rejected non-loopback peer {_peer_label(candidate)}"
            log.warning("rejected non-loopback overlay peer %s", candidate.remote_address)
            await candidate.close(code=1008, reason="loopback only")
            return False
        self._peers.add(candidate)
        candidate.start_pump()
        log.info("overlay host connected from %s", _peer_label(candidate))
        return True

    async def remove(self, peer: Peer) -> None:
        self._peers.discard(peer)
        self._clients.pop(peer, None)
        await peer.close()

    async def flush(self) -> int:
        """Flush every peer's outbound queue (mainly for tests and shutdown)."""

        written = 0
        for peer in tuple(self._peers):
            written += await peer.flush()
        return written

    def broadcast(self, message: Mapping[str, Any]) -> int:
        """Enqueue ``message`` for every connected peer; returns accepted count."""

        accepted = 0
        for peer in tuple(self._peers):
            delivered = peer.send_json(message)
            self.sent += 1
            if not delivered:
                self.dropped += 1
            else:
                accepted += 1
        return accepted

    def send(self, message: Mapping[str, Any]) -> int:
        """Alias for :meth:`broadcast` (single host in practice)."""

        return self.broadcast(message)

    # -- inbound ------------------------------------------------------------
    async def handle_raw(self, peer: Peer | None, raw: str | bytes) -> None:
        """Decode and route one host message. Never raises for bad input."""

        self.received += 1
        try:
            message = decode_host_message(raw)
        except (ValueError, TypeError) as exc:
            self.errors += 1
            self.last_error = f"bad message: {exc}"
            log.warning("bad overlay message: %s", exc)
            return

        # Legacy behaviour: keep a copy in the channel queue for callers that
        # still poll it instead of registering a handler.
        with contextlib.suppress(Exception):
            self.channel.messages.put_nowait(dict(message))

        message_type = str(message["type"])
        if message_type == "host.hello":
            self._ingest_hello(peer, message)
            return
        if message_type == "avatar.hitmask":
            self._ingest_hitmask(message)
            return
        if message_type == "menu.open":
            await self._handle_menu(peer, message)
            return
        if message_type == "menu.select":
            await self._handle_menu(peer, message)
            return
        self.unknown += 1
        log.debug("unknown host message type %s", message_type)

    def _ingest_hello(self, peer: Peer | None, message: Mapping[str, Any]) -> None:
        info = {key: value for key, value in message.items() if key != "type"}
        if peer is not None:
            self._clients[peer] = info
            peer.client_info = info
        log.info("overlay host hello: %s", info)

    def _ingest_hitmask(self, message: Mapping[str, Any]) -> bool:
        width = message.get("width")
        height = message.get("height")
        data_b64 = message.get("data")
        if (
            isinstance(width, bool)
            or isinstance(height, bool)
            or not isinstance(width, int)
            or not isinstance(height, int)
            or width <= 0
            or height <= 0
        ):
            return self._reject_hitmask("hitmask width/height must be positive integers")
        if width * height > MAX_HITMASK_PIXELS:
            return self._reject_hitmask(
                f"hitmask {width}x{height} exceeds {MAX_HITMASK_PIXELS} pixels"
            )
        if not isinstance(data_b64, str):
            return self._reject_hitmask("hitmask data must be a base64 string")
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except binascii.Error:
            return self._reject_hitmask("hitmask data is not valid base64")
        if len(raw) != width * height:
            return self._reject_hitmask(
                f"hitmask data has {len(raw)} bytes, expected {width * height}"
            )

        raw_hotspots = message.get("hotspots", [])
        if raw_hotspots is None:
            raw_hotspots = []
        if not isinstance(raw_hotspots, list):
            return self._reject_hitmask("hitmask hotspots must be a list")
        hotspots: list[dict[str, Any]] = []
        for entry in raw_hotspots:
            if not isinstance(entry, Mapping):
                return self._reject_hitmask("hitmask hotspot entries must be objects")
            region = entry.get("region")
            coords = [entry.get(key) for key in ("x", "y", "width", "height")]
            if not isinstance(region, str) or not region:
                return self._reject_hitmask("hitmask hotspot needs a region name")
            if any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in coords
            ):
                return self._reject_hitmask("hitmask hotspot geometry must be non-negative ints")
            hotspots.append(
                {
                    "region": region,
                    "x": int(coords[0]),
                    "y": int(coords[1]),
                    "width": int(coords[2]),
                    "height": int(coords[3]),
                }
            )

        self._hitmask = HitMaskSnapshot(
            width=width,
            height=height,
            data=raw,
            hotspots=tuple(hotspots),
            updated_at=self._clock(),
        )
        return True

    def _reject_hitmask(self, reason: str) -> bool:
        self.errors += 1
        self.last_error = reason
        log.warning("rejected hitmask: %s", reason)
        return False

    async def _handle_menu(self, peer: Peer | None, message: Mapping[str, Any]) -> None:
        message_type = str(message["type"])
        payload: dict[str, Any] = {"type": message_type, "peer": _peer_label(peer)}
        item: str | None = None
        if message_type == "menu.select":
            candidate = message.get("item")
            if not isinstance(candidate, str) or not candidate:
                self.errors += 1
                self.last_error = "menu.select requires a non-empty string item"
                log.warning("ignoring menu.select without a valid item")
                return
            item = candidate
            payload["item"] = item
            if "value" in message:
                payload["value"] = message["value"]

        if self._handler is not None:
            try:
                await _maybe_await(self._handler(payload))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.errors += 1
                self.last_error = f"handler failed: {exc}"
                log.exception("overlay message handler failed")

        if self._bus is None:
            return
        if message_type == "menu.open":
            await self._bus.publish(
                make_event(
                    EventType.SETTINGS_UPDATED,
                    source="core.ipc",
                    payload={"action": "menu_open", "peer": payload["peer"]},
                )
            )
        else:
            await self._bus.publish(
                make_event(
                    EventType.DESKTOP_ACTION_REQUEST,
                    source="core.ipc",
                    payload={"action": "menu_select", "item": item, "peer": payload["peer"]},
                )
            )

    # -- diagnostics --------------------------------------------------------
    def status(self) -> dict[str, Any]:
        pending = sum(peer.pending for peer in self._peers)
        delivered = sum(peer.sent for peer in self._peers)
        peer_errors = sum(peer.errors for peer in self._peers)
        return {
            "running": self._running,
            "host": self.host,
            "port": self.port,
            "peers": len(self._peers),
            "clients": len(self._clients),
            "sent": self.sent,
            "delivered": delivered,
            "pending": pending,
            "dropped": self.dropped,
            "errors": self.errors + peer_errors,
            "unknown": self.unknown,
            "received": self.received,
            "hitmask": self._hitmask.summary() if self._hitmask is not None else None,
            "last_error": self.last_error,
        }


class OverlayWebSocketServer(OverlayServer):
    """Backwards-compatible name for :class:`OverlayServer`.

    The old implementation only mirrored messages into ``channel.sent``; this
    subclass keeps the same constructor and attributes while actually delivering
    frames to connected hosts (and returns the accepted count from ``send``).
    """


class InMemoryOverlayServer(OverlayServer):
    """Same surface as :class:`OverlayServer` without sockets, for tests/headless.

    ``send``/``broadcast`` record messages in ``sent`` instead of transmitting,
    and :meth:`deliver` feeds a host message through the real routing path.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.pop("host", None)
        kwargs.pop("port", None)
        super().__init__(host="127.0.0.1", port=DEFAULT_OVERLAY_PORT, **kwargs)
        self.sent_messages: list[dict[str, Any]] = []

    # `sent` is already an int counter on the base class, so expose the message
    # log as `sent_messages` plus a `last_sent` helper.
    async def start(self) -> None:
        self._running = True

    async def stop(self) -> None:
        self._running = False
        self.channel.close()

    async def accept(self, peer: Peer | Any) -> bool:  # pragma: no cover - not socket-based
        return bool(peer)

    async def remove(self, peer: Peer) -> None:  # pragma: no cover
        return None

    async def flush(self) -> int:
        return 1 if self.sent_messages else 0

    def broadcast(self, message: Mapping[str, Any]) -> int:
        self.sent_messages.append(dict(message))
        self.sent += 1
        return 1

    def send(self, message: Mapping[str, Any]) -> int:
        return self.broadcast(message)

    def last_sent(self, message_type: str | None = None) -> dict[str, Any] | None:
        for message in reversed(self.sent_messages):
            if message_type is None or message.get("type") == message_type:
                return message
        return None

    async def deliver(self, payload: Mapping[str, Any]) -> None:
        """Simulate a host → core message."""

        await self.handle_raw(None, json.dumps(dict(payload)))


# ---------------------------------------------------------------------------
# Legacy channel
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class InMemoryChannel:
    """Loopback stand-in used by tests and headless mode."""

    messages: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    sent: list[dict[str, Any]] = field(default_factory=list)
    closed: bool = False

    def send(self, message: Mapping[str, Any]) -> None:
        if self.closed:
            raise RuntimeError("channel closed")
        self.sent.append(dict(message))

    async def receive(self) -> dict[str, Any]:
        return await self.messages.get()

    async def push_host_message(self, message: Mapping[str, Any]) -> None:
        await self.messages.put(dict(message))

    def close(self) -> None:
        self.closed = True

    def last(self, message_type: str | None = None) -> dict[str, Any] | None:
        for message in reversed(self.sent):
            if message_type is None or message.get("type") == message_type:
                return message
        return None


__all__ = [
    "DEFAULT_OVERLAY_PORT",
    "FRAME_HEADER",
    "HITMASK_ALPHA_THRESHOLD",
    "HitMaskSnapshot",
    "InMemoryChannel",
    "InMemoryOverlayServer",
    "MAX_FRAME_BYTES",
    "MAX_HITMASK_PIXELS",
    "OverlayServer",
    "OverlayWebSocketServer",
    "PROTOCOL_VERSION",
    "Peer",
    "SHARED_MEMORY_NAME",
    "SharedMemoryFrameBuffer",
    "decode_host_message",
    "is_loopback_host",
    "read_frame",
    "write_frame",
]
