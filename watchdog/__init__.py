"""Windows persistence layer: heartbeat monitor, LOCAL SYSTEM service, session guard.

Importing this package never touches pywin32 or Windows-only APIs; the service
class is constructed lazily by :func:`watchdog.service.build_service_class`.
"""

from __future__ import annotations

from watchdog.heartbeat import (
    BEAT_INTERVAL_S,
    MAX_MISSED_BEATS,
    PIPE_NAME,
    Heartbeat,
    HeartbeatMonitor,
    decode_beat,
    encode_beat,
)

__all__ = [
    "BEAT_INTERVAL_S",
    "MAX_MISSED_BEATS",
    "PIPE_NAME",
    "Heartbeat",
    "HeartbeatMonitor",
    "decode_beat",
    "encode_beat",
]
