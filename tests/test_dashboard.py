"""Tests for the loopback operator dashboard."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from core.dashboard import (
    DASHBOARD_PORT,
    MAX_PAYLOAD_BYTES,
    DashboardServer,
    is_loopback_address,
    is_loopback_host,
)

SNAPSHOT: dict[str, Any] = {
    "name": "Vespera",
    "tier": "tier_1_16gb_8vram",
    "started": True,
    "relationship": {"tone": "tsundere", "bond": 0.42, "intimacy_tier": 2},
    "focus": {"activity": "deep_work", "seconds": 1600.0, "interruption_budget": 0},
    "vram": {"used_mb": 6650, "ceiling_mb": 7350, "headroom_mb": 842},
    "memory": {"episodes": 42, "facts": 7},
    "session": {"turns": 12},
}


class FakeJournal:
    def __init__(self, markdown: str = "# 2026-12-03\nShe noticed you were quiet.") -> None:
        self.markdown = markdown
        self.calls = 0

    def digest(self, days: int = 7) -> str:
        self.calls += 1
        return self.markdown


@pytest.fixture
def dashboard() -> Iterator[tuple[DashboardServer, dict[str, Any]]]:
    state: dict[str, Any] = {"payload": dict(SNAPSHOT)}
    server = DashboardServer(lambda: state["payload"], port=0)
    server.start()
    try:
        yield server, state
    finally:
        server.stop()


def _get(server: DashboardServer, path: str) -> tuple[int, dict[str, str], bytes]:
    url = f"http://127.0.0.1:{server.status()['port']}{path}"
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status, dict(response.headers), response.read()


def _post(server: DashboardServer, path: str) -> int:
    url = f"http://127.0.0.1:{server.status()['port']}{path}"
    request = urllib.request.Request(url, data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
def test_index_serves_the_panel(dashboard) -> None:
    server, _state = dashboard
    status, headers, body = _get(server, "/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    text = body.decode()
    assert "Vespera" in text
    assert "local operator view" in text
    assert "/app.js" in text


def test_css_and_js_are_served(dashboard) -> None:
    server, _state = dashboard
    status, headers, body = _get(server, "/app.css")
    assert status == 200
    assert headers["Content-Type"].startswith("text/css")
    assert b"--rose" in body

    status, headers, body = _get(server, "/app.js")
    assert status == 200
    assert headers["Content-Type"].startswith("application/javascript")
    assert b"textContent" in body
    assert b"innerHTML" not in body


def test_status_returns_the_snapshot(dashboard) -> None:
    server, _state = dashboard
    status, headers, body = _get(server, "/api/status")
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    payload = json.loads(body)
    assert payload["name"] == "Vespera"
    assert payload["vram"]["ceiling_mb"] == 7350
    assert payload["focus"]["activity"] == "deep_work"


def test_status_is_recomputed_per_request(dashboard) -> None:
    server, state = dashboard
    state["payload"]["session"] = {"turns": 99}
    _status, _headers, body = _get(server, "/api/status")
    assert json.loads(body)["session"]["turns"] == 99


def test_unknown_path_is_404(dashboard) -> None:
    server, _state = dashboard
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(server, "/nope")
    assert excinfo.value.code == 404


def test_post_is_rejected(dashboard) -> None:
    server, _state = dashboard
    assert _post(server, "/api/status") == 405


def test_head_has_no_body(dashboard) -> None:
    server, _state = dashboard
    url = f"http://127.0.0.1:{server.status()['port']}/"
    request = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
        assert response.read() == b""


# ---------------------------------------------------------------------------
# journal
# ---------------------------------------------------------------------------
def test_journal_is_404_without_one(dashboard) -> None:
    server, _state = dashboard
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(server, "/api/journal")
    assert excinfo.value.code == 404


def test_journal_digest_is_served_when_configured() -> None:
    journal = FakeJournal()
    server = DashboardServer(lambda: dict(SNAPSHOT), port=0, journal=journal)
    server.start()
    try:
        status, _headers, body = _get(server, "/api/journal")
        assert status == 200
        assert json.loads(body)["markdown"].startswith("# 2026-12-03")
        assert journal.calls == 1
    finally:
        server.stop()


def test_journal_failure_is_a_500() -> None:
    class Broken:
        def digest(self, days: int = 7) -> str:
            raise RuntimeError("disk gone")

    server = DashboardServer(lambda: dict(SNAPSHOT), port=0, journal=Broken())
    server.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(server, "/api/journal")
        assert excinfo.value.code == 500
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# security posture
# ---------------------------------------------------------------------------
def test_security_headers_on_every_response(dashboard) -> None:
    server, _state = dashboard
    for path in ("/", "/app.css", "/app.js", "/api/status"):
        _status, headers, _body = _get(server, path)
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Cache-Control"] == "no-store"


def test_non_loopback_bind_is_refused() -> None:
    with pytest.raises(ValueError):
        DashboardServer(lambda: {}, host="0.0.0.0")
    with pytest.raises(ValueError):
        DashboardServer(lambda: {}, host="192.168.1.24")


def test_loopback_helpers() -> None:
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("localhost")
    assert is_loopback_host("::1")
    assert not is_loopback_host("0.0.0.0")
    assert is_loopback_address("127.0.0.1")
    assert is_loopback_address("::ffff:127.0.0.1")
    assert not is_loopback_address("192.168.1.24")


def test_snapshot_is_size_capped() -> None:
    big = {"started": True, "blob": "x" * (MAX_PAYLOAD_BYTES * 2)}
    server = DashboardServer(lambda: big, port=0)
    server.start()
    try:
        status, _headers, body = _get(server, "/api/status")
        assert status == 200
        assert len(body) < MAX_PAYLOAD_BYTES
        payload = json.loads(body)
        assert payload["truncated"] is True
    finally:
        server.stop()


def test_snapshot_failure_becomes_a_500(dashboard) -> None:
    server, _state = dashboard

    def boom() -> dict[str, Any]:
        raise RuntimeError("core gone")

    server.snapshot = boom
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(server, "/api/status")
    assert excinfo.value.code == 500


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------
def test_start_is_idempotent(dashboard) -> None:
    server, _state = dashboard
    port = server.status()["port"]
    server.start()
    assert server.status()["port"] == port
    assert server.running is True


def test_stop_without_start_is_safe() -> None:
    server = DashboardServer(lambda: {})
    server.stop()
    assert server.running is False
    assert server.status()["running"] is False


def test_stop_is_idempotent() -> None:
    server = DashboardServer(lambda: {})
    server.start()
    server.stop()
    server.stop()
    assert server.running is False


def test_port_in_use_raises_a_clear_oserror() -> None:
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    busy_port = holder.getsockname()[1]
    server = DashboardServer(lambda: {}, port=busy_port)
    try:
        with pytest.raises(OSError) as excinfo:
            server.start()
        assert "cannot bind the dashboard" in str(excinfo.value)
    finally:
        server.stop()
        holder.close()


def test_status_reports_a_url_and_request_count(dashboard) -> None:
    server, _state = dashboard
    before = server.status()["requests"]
    _get(server, "/app.css")
    status = server.status()
    assert status["url"].startswith("http://127.0.0.1:")
    assert status["host"] == "127.0.0.1"
    assert status["requests"] > before


def test_default_port_constant() -> None:
    assert DASHBOARD_PORT == 8791
