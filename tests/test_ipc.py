"""Tests for the loopback overlay IPC: peers, hitmasks, menu routing and frames."""

from __future__ import annotations

import asyncio
import base64
import json
import struct

import pytest

from avatar_3d.overlay import OverlayController, OverlaySettings
from core.events import EventBus, EventType
from core.ipc import (
    DEFAULT_OVERLAY_PORT,
    FRAME_HEADER,
    MAX_FRAME_BYTES,
    MAX_HITMASK_PIXELS,
    HitMaskSnapshot,
    InMemoryChannel,
    InMemoryOverlayServer,
    OverlayServer,
    OverlayWebSocketServer,
    Peer,
    SharedMemoryFrameBuffer,
    decode_host_message,
    is_loopback_host,
    read_frame,
    write_frame,
)


class FakePeer:
    """Minimal websocket stand-in."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.remote_address = (host, 5555)
        self.sent: list[str] = []
        self.closed: tuple[int, str] | None = None
        self.fail = False

    async def send_text(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("socket gone")
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


def _hitmask_message(width: int = 2, height: int = 2, alpha: bytes | None = None) -> dict:
    data = alpha if alpha is not None else bytes([0, 0, 0, 255])
    return {
        "v": 1,
        "type": "avatar.hitmask",
        "width": width,
        "height": height,
        "encoding": "raw-alpha",
        "data": base64.b64encode(data).decode("ascii"),
        "hotspots": [
            {"region": "head", "x": 0, "y": 0, "width": 1, "height": 1},
            {"region": "menu", "x": 1, "y": 0, "width": 1, "height": 1},
        ],
    }


# ---------------------------------------------------------------------------
# Loopback validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("127.8.9.10", True),
        ("::1", True),
        ("localhost", True),
        ("0.0.0.0", False),
        ("192.168.1.10", False),
        ("example.com", False),
        ("", False),
        (None, False),
    ],
)
def test_loopback_host_validation(host: str | None, expected: bool) -> None:
    assert is_loopback_host(host) is expected


def test_server_refuses_non_loopback_bind() -> None:
    with pytest.raises(ValueError, match="loopback"):
        OverlayServer(host="0.0.0.0")
    with pytest.raises(ValueError, match="port"):
        OverlayServer(port=0)


# ---------------------------------------------------------------------------
# Shared memory frames
# ---------------------------------------------------------------------------
def test_frame_round_trip() -> None:
    buffer = bytearray(1024)
    written = write_frame(buffer, 7, {"type": "avatar.viseme", "amplitude": 0.4})
    assert written > FRAME_HEADER.size
    sequence, payload = read_frame(buffer[:written])
    assert sequence == 7
    assert payload["amplitude"] == 0.4


def test_oversized_frame_is_rejected() -> None:
    buffer = bytearray(1024)
    with pytest.raises(ValueError, match="exceeds"):
        write_frame(buffer, 1, {"text": "x" * (MAX_FRAME_BYTES + 10)})
    with pytest.raises(ValueError, match="too small"):
        write_frame(bytearray(4), 1, {"type": "x"})


def test_torn_and_corrupt_frames_return_none() -> None:
    torn = bytearray(32)
    FRAME_HEADER.pack_into(torn, 0, 100, 1)  # declares 100 bytes, buffer has 24
    assert read_frame(torn) is None

    oversized = bytearray(64)
    FRAME_HEADER.pack_into(oversized, 0, MAX_FRAME_BYTES + 1, 2)
    assert read_frame(oversized) is None

    corrupt = bytearray(64)
    FRAME_HEADER.pack_into(corrupt, 0, 3, 3)
    corrupt[FRAME_HEADER.size : FRAME_HEADER.size + 3] = b"{x\x00"
    assert read_frame(corrupt) is None


def test_shared_buffer_drain_returns_each_frame_once() -> None:
    buffer = SharedMemoryFrameBuffer(256)
    buffer.write({"frame": 1})
    assert buffer.latest is not None

    first = buffer.drain()
    assert first is not None
    assert first[1]["frame"] == 1
    assert buffer.drain() is None

    buffer.write({"frame": 2})
    second = buffer.drain()
    assert second is not None
    assert second[1]["frame"] == 2
    assert buffer.drained == 2
    assert buffer.written == 2


def test_shared_buffer_counts_oversized_writes() -> None:
    buffer = SharedMemoryFrameBuffer(128)
    with pytest.raises(ValueError):
        buffer.write({"blob": "x" * 200})
    assert buffer.dropped == 1
    assert buffer.latest is None


# ---------------------------------------------------------------------------
# Peer queue
# ---------------------------------------------------------------------------
def test_peer_drops_oldest_when_queue_is_full() -> None:
    async def scenario() -> tuple[Peer, FakePeer, int]:
        websocket = FakePeer()
        peer = Peer(websocket, queue_limit=2)
        assert peer.send_json({"n": 1}) is True
        assert peer.send_json({"n": 2}) is True
        assert peer.send_json({"n": 3}) is False
        written = await peer.flush()
        await peer.close()
        return peer, websocket, written

    peer, websocket, written = asyncio.run(scenario())
    assert peer.dropped == 1
    assert written == 2
    assert peer.sent == 2
    frames = [json.loads(text) for text in websocket.sent]
    assert [frame["n"] for frame in frames] == [2, 3]


def test_peer_flush_failure_marks_peer_closed() -> None:
    async def scenario() -> Peer:
        websocket = FakePeer()
        websocket.fail = True
        peer = Peer(websocket)
        peer.send_json({"n": 1})
        await peer.flush()
        return peer

    peer = asyncio.run(scenario())
    assert peer.closed is True
    assert peer.errors == 1
    assert peer.send_json({"n": 2}) is False
    assert peer.dropped == 1


def test_peer_rejects_unserialisable_and_oversized_payloads() -> None:
    peer = Peer(FakePeer())
    assert peer.send_json({"bad": object()}) is False
    assert peer.errors == 1
    assert peer.send_json({"blob": "x" * (MAX_FRAME_BYTES + 20)}) is False
    assert peer.errors == 2
    assert peer.pending == 0
    assert peer.queue_limit == 128


# ---------------------------------------------------------------------------
# Server accept / broadcast
# ---------------------------------------------------------------------------
def test_broadcast_reaches_every_loopback_peer() -> None:
    async def scenario() -> tuple[OverlayServer, FakePeer, FakePeer]:
        server = OverlayServer()
        first, second = FakePeer(), FakePeer(host="::1")
        assert await server.accept(first) is True
        assert await server.accept(second) is True
        assert server.peer_count == 2
        assert server.broadcast({"v": 1, "type": "avatar.frame"}) == 2
        await server.flush()
        await server.stop()
        return server, first, second

    server, first, second = asyncio.run(scenario())
    assert len(first.sent) == 1
    assert len(second.sent) == 1
    assert json.loads(first.sent[0])["type"] == "avatar.frame"
    assert first.closed is not None
    assert server.status()["peers"] == 0


def test_non_loopback_peer_is_rejected() -> None:
    async def scenario() -> tuple[OverlayServer, FakePeer]:
        server = OverlayServer()
        remote = FakePeer(host="203.0.113.5")
        accepted = await server.accept(remote)
        assert accepted is False
        return server, remote

    server, remote = asyncio.run(scenario())
    assert remote.closed == (1008, "loopback only")
    assert server.peer_count == 0
    assert server.status()["errors"] == 1
    assert "non-loopback" in str(server.status()["last_error"])


def test_peer_without_address_is_accepted() -> None:
    async def scenario() -> bool:
        server = OverlayServer()
        peer = FakePeer()
        peer.remote_address = None
        accepted = await server.accept(peer)
        await server.flush()
        await server.stop()
        return accepted

    assert asyncio.run(scenario()) is True


def test_status_reports_queues_and_delivery() -> None:
    async def scenario() -> tuple[dict, dict]:
        server = OverlayServer()
        peer = Peer(FakePeer(), queue_limit=1)
        await server.accept(peer)
        server.broadcast({"v": 1, "type": "avatar.frame"})
        server.broadcast({"v": 1, "type": "avatar.frame"})
        queued = server.status()
        await server.flush()
        delivered = server.status()
        await server.stop()
        return queued, delivered

    queued, delivered = asyncio.run(scenario())
    assert queued["sent"] == 2
    assert queued["dropped"] == 1
    assert queued["peers"] == 1
    assert delivered["delivered"] == 1
    assert delivered["pending"] == 0


# ---------------------------------------------------------------------------
# Hitmask ingestion
# ---------------------------------------------------------------------------
def test_hitmask_ingestion_and_region_lookup() -> None:
    async def scenario() -> InMemoryOverlayServer:
        server = InMemoryOverlayServer()
        await server.deliver(_hitmask_message())
        return server

    server = asyncio.run(scenario())
    mask = server.hitmask
    assert isinstance(mask, HitMaskSnapshot)
    assert (mask.width, mask.height) == (2, 2)
    assert mask.region_at(0, 0) == "head"
    assert mask.region_at(1, 0) == "menu"
    assert mask.region_at(1, 1) == "body"  # opaque, no hotspot
    summary = server.status()["hitmask"]
    assert summary["width"] == 2
    assert summary["hotspots"] == 2
    assert set(summary["regions"]) == {"head", "menu"}


def test_hitmask_data_length_must_match_dimensions() -> None:
    async def scenario() -> InMemoryOverlayServer:
        server = InMemoryOverlayServer()
        message = _hitmask_message(width=2, height=2, alpha=b"\x00\x01\x02")
        await server.deliver(message)
        return server

    server = asyncio.run(scenario())
    assert server.hitmask is None
    assert server.status()["errors"] == 1
    assert "bytes" in str(server.status()["last_error"])


def test_hitmask_rejects_invalid_base64() -> None:
    async def scenario() -> InMemoryOverlayServer:
        server = InMemoryOverlayServer()
        message = _hitmask_message()
        message["data"] = "not base64!!"
        await server.deliver(message)
        return server

    server = asyncio.run(scenario())
    assert server.hitmask is None
    assert server.status()["errors"] == 1
    assert "base64" in str(server.status()["last_error"])


def test_hitmask_rejects_oversized_and_bad_geometry() -> None:
    async def scenario() -> InMemoryOverlayServer:
        server = InMemoryOverlayServer()
        too_big = _hitmask_message(width=3000, height=2000, alpha=b"\x00" * 8)
        too_big["data"] = base64.b64encode(b"\x00").decode("ascii")
        await server.deliver(too_big)
        await server.deliver(
            {
                "v": 1,
                "type": "avatar.hitmask",
                "width": 1,
                "height": 1,
                "data": base64.b64encode(b"\xff").decode("ascii"),
                "hotspots": [{"region": "head", "x": -1, "y": 0, "width": 1, "height": 1}],
            }
        )
        return server

    server = asyncio.run(scenario())
    assert server.hitmask is None
    assert server.status()["errors"] == 2
    assert MAX_HITMASK_PIXELS == 4_000_000


def test_hitmask_snapshot_validates_itself() -> None:
    with pytest.raises(ValueError, match="bytes"):
        HitMaskSnapshot(width=2, height=2, data=b"\x00")
    snapshot = HitMaskSnapshot(width=1, height=1, data=b"\xff")
    assert snapshot.region_at(0, 0) == "body"
    assert snapshot.region_at(5, 5) == "none"


# ---------------------------------------------------------------------------
# Menu routing
# ---------------------------------------------------------------------------
def _menu_events(bus: EventBus) -> list:
    return [event for event in bus.history if event.type in {EventType.SETTINGS_UPDATED, EventType.DESKTOP_ACTION_REQUEST}]


def test_menu_open_calls_handler_and_publishes_one_event() -> None:
    async def scenario() -> tuple[InMemoryOverlayServer, EventBus, list[dict]]:
        bus = EventBus()
        seen: list[dict] = []
        server = InMemoryOverlayServer(bus=bus, on_message=seen.append)
        await server.deliver({"v": 1, "type": "menu.open"})
        await bus.drain()
        return server, bus, seen

    server, bus, seen = asyncio.run(scenario())
    assert seen == [{"type": "menu.open", "peer": "unknown"}]
    events = _menu_events(bus)
    assert len(events) == 1
    assert events[0].type is EventType.SETTINGS_UPDATED
    assert events[0].payload["action"] == "menu_open"
    assert server.status()["received"] == 1


def test_menu_select_validates_item_and_publishes_event() -> None:
    async def scenario() -> tuple[InMemoryOverlayServer, EventBus, list[dict]]:
        bus = EventBus()
        seen: list[dict] = []
        server = InMemoryOverlayServer(bus=bus, on_message=seen.append)
        await server.deliver({"v": 1, "type": "menu.select", "item": "fps"})
        await bus.drain()
        return server, bus, seen

    server, bus, seen = asyncio.run(scenario())
    assert seen[0]["item"] == "fps"
    events = _menu_events(bus)
    assert len(events) == 1
    assert events[0].type is EventType.DESKTOP_ACTION_REQUEST
    assert events[0].payload == {
        "action": "menu_select",
        "item": "fps",
        "peer": "unknown",
    }


def test_menu_select_without_item_is_rejected_without_event() -> None:
    async def scenario() -> tuple[InMemoryOverlayServer, EventBus]:
        bus = EventBus()
        server = InMemoryOverlayServer(bus=bus, on_message=lambda _payload: None)
        await server.deliver({"v": 1, "type": "menu.select"})
        await bus.drain()
        return server, bus

    server, bus = asyncio.run(scenario())
    assert server.status()["errors"] == 1
    assert _menu_events(bus) == []


def test_handler_exception_is_isolated_and_event_still_published() -> None:
    async def scenario() -> tuple[InMemoryOverlayServer, EventBus]:
        bus = EventBus()
        calls = {"count": 0}

        async def broken(_payload: dict) -> None:
            calls["count"] += 1
            raise RuntimeError("handler exploded")

        server = InMemoryOverlayServer(bus=bus, on_message=broken)
        await server.deliver({"v": 1, "type": "menu.open"})
        await bus.drain()
        assert calls["count"] == 1
        return server, bus

    server, bus = asyncio.run(scenario())
    assert server.status()["errors"] == 1
    assert "handler exploded" in str(server.status()["last_error"])
    assert len(_menu_events(bus)) == 1


def test_handler_may_be_async() -> None:
    async def scenario() -> list[dict]:
        seen: list[dict] = []

        async def handler(payload: dict) -> None:
            await asyncio.sleep(0)
            seen.append(payload)

        server = InMemoryOverlayServer(on_message=handler)
        await server.deliver({"v": 1, "type": "menu.select", "item": "quit"})
        return seen

    assert asyncio.run(scenario())[0]["item"] == "quit"


def test_unknown_message_type_is_counted_not_an_error() -> None:
    async def scenario() -> InMemoryOverlayServer:
        server = InMemoryOverlayServer()
        await server.deliver({"v": 1, "type": "something.else"})
        return server

    server = asyncio.run(scenario())
    assert server.status()["unknown"] == 1
    assert server.status()["errors"] == 0


def test_bad_input_is_counted() -> None:
    async def scenario() -> InMemoryOverlayServer:
        server = InMemoryOverlayServer()
        await server.handle_raw(None, b"not json")
        await server.handle_raw(None, json.dumps({"v": 99, "type": "menu.open"}))
        await server.handle_raw(None, json.dumps({"v": 1, "type": "nope"}))
        return server

    server = asyncio.run(scenario())
    assert server.status()["errors"] == 3
    assert server.status()["received"] == 3


def test_host_hello_records_client_info() -> None:
    async def scenario() -> tuple[OverlayServer, FakePeer]:
        server = OverlayServer()
        websocket = FakePeer()
        peer = Peer(websocket)
        await server.accept(peer)
        await server.handle_raw(
            peer,
            json.dumps({"v": 1, "type": "host.hello", "fps_cap": 60, "screen": 1}),
        )
        status = server.status()
        await server.stop()
        return status, peer

    status, peer = asyncio.run(scenario())
    assert status["clients"] == 1
    assert peer.client_info["fps_cap"] == 60


# ---------------------------------------------------------------------------
# In-memory server + legacy API
# ---------------------------------------------------------------------------
def test_in_memory_server_can_back_the_overlay_controller() -> None:
    server = InMemoryOverlayServer()
    controller = OverlayController(OverlaySettings(fps=60), transport=server)
    controller.set_fps(30)
    controller.push_frame({"blendshapes": {}, "gaze": [0.0, 0.0]})
    assert controller.settings.fps == 30
    assert server.last_sent("overlay.configure")["settings"]["fps"] == 30
    assert server.last_sent("avatar.frame") is not None
    assert server.status()["sent"] == 2


def test_legacy_names_and_channel_still_work() -> None:
    server = OverlayWebSocketServer()
    assert isinstance(server, OverlayServer)
    assert isinstance(server.channel, InMemoryChannel)
    assert DEFAULT_OVERLAY_PORT == 8788
    assert server.send({"v": 1, "type": "avatar.frame"}) == 0

    async def scenario() -> dict:
        await server.handle_raw(None, json.dumps({"v": 1, "type": "host.hello"}))
        return await server.channel.receive()

    assert asyncio.run(scenario())["type"] == "host.hello"
    assert server.channel.last("host.hello") is None  # channel only receives here


def test_in_memory_server_deliver_and_start_stop() -> None:
    async def scenario() -> tuple[InMemoryOverlayServer, EventBus]:
        bus = EventBus()
        server = InMemoryOverlayServer(bus=bus)
        await server.start()
        assert server.running is True
        await server.deliver(_hitmask_message())
        await server.deliver({"v": 1, "type": "menu.open"})
        await bus.drain()
        await server.stop()
        return server, bus

    server, bus = asyncio.run(scenario())
    assert server.running is False
    assert server.hitmask is not None
    assert len(_menu_events(bus)) == 1


def test_decode_host_message_enforces_shape_and_version() -> None:
    assert decode_host_message(b'{"v":1,"type":"menu.open"}')["type"] == "menu.open"
    with pytest.raises(ValueError):
        decode_host_message(b'{"v":2,"type":"menu.open"}')
    with pytest.raises(ValueError):
        decode_host_message(b"[1,2,3]")
    with pytest.raises(ValueError):
        decode_host_message(b'{"v":1,"type":"nope"}')
    with pytest.raises(ValueError):
        decode_host_message(b'{"v":1,"type":"menu.open","blob":"' + b"x" * MAX_FRAME_BYTES + b'"}')


def test_frame_header_is_stable() -> None:
    assert FRAME_HEADER.size == 8
    assert struct.calcsize("<II") == FRAME_HEADER.size
    assert b"\x00" * 4 in struct.pack("<II", 0, 0)
