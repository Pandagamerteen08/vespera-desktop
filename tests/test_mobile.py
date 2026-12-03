"""Tests for the LAN phone companion (Vespera Pocket)."""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from contextlib import contextmanager

from core.mobile import (
    APP_CSS,
    APP_JS,
    INDEX_HTML,
    MAX_BODY_BYTES,
    MobileServer,
    PairingGate,
    _icon_png,
)

CODE = "424242"


class FakeBridge:
    def __init__(self) -> None:
        self.chats: list[str] = []
        self.menus: list[tuple[str, object]] = []

    def status(self) -> dict:
        return {
            "name": "Vespera",
            "tier": "tier_1_16gb_8vram",
            "started": True,
            "tone": "tsundere",
            "intimacy_tier": 1,
            "turns": 4,
            "idle_seconds": 3.2,
            "fps": 60,
            "permissions": {
                "desktop_antics": True,
                "screen_vision": True,
                "pause_music": True,
            },
        }

    def chat(self, text: str) -> dict:
        self.chats.append(text)
        return {"reply": f"echo:{text}", "emotion": "neutral", "language": "en", "intensity": 0.4}

    def menu(self, item: str, value: object = None) -> dict:
        self.menus.append((item, value))
        return {"handled": True, "item": item, "message": "ok", "refresh": True, "data": {}}


@contextmanager
def running(gate: PairingGate | None = None) -> Iterator[tuple[MobileServer, FakeBridge]]:
    bridge = FakeBridge()
    server = MobileServer(
        bridge, host="127.0.0.1", port=0, gate=gate or PairingGate(code=CODE)
    )
    server.start()
    try:
        yield server, bridge
    finally:
        server.stop()


def request(
    server: MobileServer,
    method: str,
    path: str,
    *,
    body: object | None = None,
    raw: bytes | None = None,
    token: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    headers: dict[str, str] = {}
    payload: bytes | None
    if raw is not None:
        payload = raw
        headers["Content-Type"] = content_type
    elif body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = content_type
    else:
        payload = None
    if token:
        headers["X-Vespera-Token"] = token
    connection.request(method, path, body=payload, headers=headers)
    response = connection.getresponse()
    data = response.read()
    status = response.status
    response_headers = dict(response.getheaders())
    connection.close()
    return status, response_headers, data


def json_body(data: bytes) -> dict:
    return json.loads(data.decode("utf-8"))


def pair(server: MobileServer) -> str:
    status, _headers, data = request(server, "POST", "/api/pair", body={"code": CODE})
    assert status == 200
    return str(json_body(data)["token"])


# ---------------------------------------------------------------------------
# static app
# ---------------------------------------------------------------------------
def test_index_serves_mobile_app_with_security_headers() -> None:
    with running() as (server, _bridge):
        status, headers, data = request(server, "GET", "/")
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        body = data.decode()
        assert "Vespera Pocket" in body
        assert 'name="viewport"' in body
        assert "width=device-width" in body
        assert "default-src 'self'" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"].startswith("public")


def test_static_assets_have_correct_types() -> None:
    with running() as (server, _bridge):
        for path, expected in (
            ("/app.js", "application/javascript"),
            ("/app.css", "text/css"),
            ("/manifest.webmanifest", "application/manifest+json"),
            ("/icon.svg", "image/svg+xml"),
        ):
            status, headers, data = request(server, "GET", path)
            assert status == 200, path
            assert headers["Content-Type"].startswith(expected), path
            assert data


def test_unknown_and_traversal_paths_are_404() -> None:
    with running() as (server, _bridge):
        assert request(server, "GET", "/nope")[0] == 404
        assert request(server, "GET", "/%2e%2e/%2e%2e/etc/passwd")[0] == 404


def test_options_is_refused() -> None:
    with running() as (server, _bridge):
        assert request(server, "OPTIONS", "/api/chat")[0] == 405


# ---------------------------------------------------------------------------
# pairing
# ---------------------------------------------------------------------------
def test_pairing_exchanges_the_code_for_a_token() -> None:
    with running() as (server, _bridge):
        assert request(server, "POST", "/api/pair", body={"code": "000000"})[0] == 401
        status, _headers, data = request(server, "POST", "/api/pair", body={"code": CODE})
        assert status == 200
        token = json_body(data)["token"]
        assert token
        assert request(server, "GET", "/api/status", token=token)[0] == 200


def test_status_requires_a_token_and_leaks_no_paths() -> None:
    with running() as (server, _bridge):
        assert request(server, "GET", "/api/status")[0] == 401
        status, _headers, data = request(server, "GET", "/api/status", token=pair(server))
        assert status == 200
        payload = json_body(data)
        assert payload["name"] == "Vespera"
        assert payload["turns"] == 4
        assert "path" not in json.dumps(payload)
        assert "settings" not in json.dumps(payload)


def test_failure_throttle_locks_the_address() -> None:
    gate = PairingGate(code=CODE, max_failures=2)
    with running(gate) as (server, _bridge):
        assert request(server, "POST", "/api/pair", body={"code": "111111"})[0] == 401
        assert request(server, "POST", "/api/pair", body={"code": "222222"})[0] == 401
        assert request(server, "POST", "/api/pair", body={"code": CODE})[0] == 429


def test_tokens_expire() -> None:
    class Clock:
        now = 1000.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    gate = PairingGate(code=CODE, clock=clock, token_ttl_s=60)
    token = gate.unlock(CODE, "127.0.0.1")
    assert token and gate.verify(token)
    clock.now = 1100.0
    assert gate.verify(token) is False


# ---------------------------------------------------------------------------
# chat
# ---------------------------------------------------------------------------
def test_chat_round_trip_reaches_the_bridge() -> None:
    with running() as (server, bridge):
        token = pair(server)
        status, _headers, data = request(
            server, "POST", "/api/chat", body={"text": "  hello  "}, token=token
        )
        assert status == 200
        assert json_body(data)["reply"] == "echo:hello"
        assert bridge.chats == ["hello"]


def test_chat_rejects_empty_long_and_non_object_bodies() -> None:
    with running() as (server, _bridge):
        token = pair(server)
        assert request(server, "POST", "/api/chat", body={"text": "   "}, token=token)[0] == 400
        assert (
            request(server, "POST", "/api/chat", body={"text": "x" * 5000}, token=token)[0] == 400
        )
        assert (
            request(server, "POST", "/api/chat", raw=b'["hi"]', token=token)[0] == 400
        )


def test_chat_requires_json_content_type_and_a_small_body() -> None:
    with running() as (server, _bridge):
        token = pair(server)
        assert (
            request(
                server,
                "POST",
                "/api/chat",
                raw=b'{"text":"hi"}',
                token=token,
                content_type="text/plain",
            )[0]
            == 415
        )
        oversized = b'{"text":"' + b"a" * (MAX_BODY_BYTES + 10) + b'"}'
        assert request(server, "POST", "/api/chat", raw=oversized, token=token)[0] == 413


def test_invalid_json_is_rejected() -> None:
    with running() as (server, _bridge):
        token = pair(server)
        assert request(server, "POST", "/api/chat", raw=b"{", token=token)[0] == 400


# ---------------------------------------------------------------------------
# menu
# ---------------------------------------------------------------------------
def test_menu_allowlist_and_passthrough() -> None:
    with running() as (server, bridge):
        token = pair(server)
        status, _headers, data = request(
            server, "POST", "/api/menu", body={"item": "antics", "value": False}, token=token
        )
        assert status == 200
        assert json_body(data)["handled"] is True
        assert bridge.menus == [("antics", False)]
        assert (
            request(server, "POST", "/api/menu", body={"item": "quit"}, token=token)[0] == 400
        )
        assert request(server, "POST", "/api/menu", body={"item": ""}, token=token)[0] == 400


def test_menu_requires_authentication() -> None:
    with running() as (server, _bridge):
        assert request(server, "POST", "/api/menu", body={"item": "antics"})[0] == 401


# ---------------------------------------------------------------------------
# iOS / installable shell
# ---------------------------------------------------------------------------
def png_dimensions(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "missing PNG signature"
    assert data[12:16] == b"IHDR", "first chunk must be IHDR"
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def test_home_screen_icons_are_real_pngs() -> None:
    with running() as (server, _bridge):
        for path, size in (
            ("/apple-touch-icon.png", (180, 180)),
            ("/icon-192.png", (192, 192)),
        ):
            status, headers, data = request(server, "GET", path)
            assert status == 200, path
            assert headers["Content-Type"] == "image/png", path
            assert png_dimensions(data) == size, path
            assert data.endswith(b"IEND\xaeB`\x82"), path


def test_icon_bytes_are_generated_once_and_square() -> None:
    first = _icon_png(180)
    assert first is _icon_png(180)
    assert png_dimensions(first) == (180, 180)
    assert png_dimensions(_icon_png(192)) == (192, 192)
    assert len(first) < 64 * 1024


def test_manifest_is_json_and_lists_png_icons() -> None:
    with running() as (server, _bridge):
        status, _headers, data = request(server, "GET", "/manifest.webmanifest")
        assert status == 200
        manifest = json_body(data)
        assert manifest["display"] == "standalone"
        assert manifest["start_url"] == "/"
        assert manifest["theme_color"] == "#141017"
        icons = {icon["src"]: icon for icon in manifest["icons"]}
        assert icons["/apple-touch-icon.png"]["sizes"] == "180x180"
        assert icons["/icon-192.png"]["sizes"] == "192x192"
        assert icons["/apple-touch-icon.png"]["type"] == "image/png"
        for icon in manifest["icons"]:
            assert "http" not in icon["src"]


def test_html_carries_the_ios_install_tags() -> None:
    for needle in (
        'name="apple-mobile-web-app-capable" content="yes"',
        'name="apple-mobile-web-app-status-bar-style"',
        'name="apple-mobile-web-app-title"',
        'rel="apple-touch-icon" href="/apple-touch-icon.png"',
        "viewport-fit=cover",
    ):
        assert needle in INDEX_HTML, needle
    assert "maximum-scale=1" not in INDEX_HTML


def test_shell_references_no_remote_assets() -> None:
    for name, text in (("index", INDEX_HTML), ("css", APP_CSS), ("js", APP_JS)):
        assert "http://" not in text, name
        assert "https://" not in text, name


def test_shell_handles_the_ios_keyboard_and_offline_state() -> None:
    assert "visualViewport" in APP_JS
    assert "--app-height" in APP_JS
    assert "--app-height" in APP_CSS
    assert '"offline"' in APP_JS and '"online"' in APP_JS
    assert "visibilitychange" in APP_JS
    assert "-webkit-text-size-adjust" in APP_CSS
    assert "touch-action: manipulation" in APP_CSS
