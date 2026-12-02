"""Vespera Pocket — phone companion served by the desktop core.

The phone never runs a model. It is a thin, installable web app served by the
local core over the home LAN: the PC keeps memory, persona and GPU work, and the
phone gets text chat plus the safe subset of the customization menu.

Security posture:

* opt-in only (``vespera-core --mobile``), never started by default;
* a six-digit pairing code printed on the PC is exchanged once for a bearer
  token, compared in constant time and throttled per client address;
* no CORS headers and a custom token header, so a random website cannot post to
  the LAN address through the phone's browser;
* JSON-only bodies with a hard size cap, strict CSP, no absolute paths in the
  status payload, and no endpoint that talks to the internet.

This is deliberately *not* a way to expose the core beyond the LAN: do not port
forward it, and stop the process (or use the kill-switch) when you are done.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Coroutine, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

MOBILE_DEFAULT_PORT = 8790
MAX_BODY_BYTES = 8 * 1024
TOKEN_TTL_S = 7 * 24 * 3600
FAILURE_WINDOW_S = 60.0
MAX_FAILURES = 8

#: Menu ids the phone may change. Anything that needs a native file picker or a
#: renderer restart stays on the desktop.
MOBILE_MENU_ITEMS: frozenset[str] = frozenset(
    {
        "antics",
        "subtitles",
        "screen_vision",
        "media_control",
        "pause_music",
        "proactivity",
        "language",
        "fps",
        "resolution",
        "outfit",
        "kill_switch",
    }
)


# ---------------------------------------------------------------------------
# pairing / tokens
# ---------------------------------------------------------------------------
class PairingGate:
    """Six-digit codes, bearer tokens and a per-address failure throttle."""

    def __init__(
        self,
        *,
        code: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        token_ttl_s: float = TOKEN_TTL_S,
        max_failures: int = MAX_FAILURES,
        window_s: float = FAILURE_WINDOW_S,
    ) -> None:
        self.code = code or f"{secrets.randbelow(1_000_000):06d}"
        if not (self.code.isdigit() and len(self.code) == 6):
            raise ValueError("pairing code must be six digits")
        self._clock = clock
        self._token_ttl_s = float(token_ttl_s)
        self._max_failures = int(max_failures)
        self._window_s = float(window_s)
        self._tokens: dict[str, float] = {}
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def locked(self, address: str, *, now: float | None = None) -> bool:
        moment = self._clock() if now is None else float(now)
        bucket = self._failures.get(address)
        if not bucket:
            return False
        self._trim(bucket, moment)
        return len(bucket) >= self._max_failures

    def unlock(self, code: str, address: str) -> str | None:
        """Return a bearer token for a correct code, else record a failure."""

        moment = self._clock()
        if self.locked(address, now=moment):
            return None
        if not isinstance(code, str) or not secrets.compare_digest(code.strip(), self.code):
            self._failures[address].append(moment)
            return None
        self._failures.pop(address, None)
        token = secrets.token_urlsafe(32)
        self._tokens[token] = moment
        return token

    def verify(self, token: str | None) -> bool:
        if not token:
            return False
        now = self._clock()
        self._prune(now)
        issued = self._tokens.get(token)
        if issued is None:
            return False
        return (now - issued) < self._token_ttl_s

    def revoke_all(self) -> None:
        self._tokens.clear()

    def _trim(self, bucket: deque[float], now: float) -> None:
        while bucket and now - bucket[0] > self._window_s:
            bucket.popleft()

    def _prune(self, now: float) -> None:
        expired = [
            token for token, issued in self._tokens.items() if now - issued >= self._token_ttl_s
        ]
        for token in expired:
            del self._tokens[token]


# ---------------------------------------------------------------------------
# bridge to the orchestrator
# ---------------------------------------------------------------------------
class MobileBridge:
    """Marshals phone requests onto the core's event loop.

    HTTP requests run on worker threads; SQLite and the core's async state belong
    to the main loop, so every call is scheduled there and never touched
    directly.
    """

    def __init__(self, core: Any, loop: asyncio.AbstractEventLoop) -> None:
        self.core = core
        self.loop = loop

    def _run(self, factory: Callable[[], Coroutine[Any, Any, Any]], timeout: float) -> Any:
        if self.loop.is_closed():
            raise RuntimeError("core loop is closed")
        future = asyncio.run_coroutine_threadsafe(factory(), self.loop)
        return future.result(timeout)

    def status(self) -> dict[str, Any]:
        return self._run(self._status, 5.0)

    async def _status(self) -> dict[str, Any]:
        snapshot = self.core.status()
        pacing = snapshot.get("pacing") or {}
        session = snapshot.get("session") or {}
        relationship = snapshot.get("relationship") or {}
        return {
            "name": self.core.runtime.avatar.name,
            "tier": snapshot.get("tier"),
            "started": snapshot.get("started"),
            "tone": relationship.get("tone"),
            "intimacy_tier": relationship.get("tier", relationship.get("intimacy_tier")),
            "turns": session.get("turns", 0),
            "idle_seconds": snapshot.get("idle_seconds", 0),
            "fps": pacing.get("current_fps") or self.core.runtime.avatar.fps,
            "permissions": snapshot.get("permissions") or {},
        }

    def chat(self, text: str) -> dict[str, Any]:
        return self._run(lambda: self._chat(text), 120.0)

    async def _chat(self, text: str) -> dict[str, Any]:
        envelope = await self.core.handle_transcript(text)
        return {
            "reply": envelope.reply,
            "emotion": envelope.emotion,
            "language": envelope.language,
            "intensity": envelope.intensity,
        }

    def menu(self, item: str, value: Any = None) -> dict[str, Any]:
        return self._run(lambda: self._menu(item, value), 30.0)

    async def _menu(self, item: str, value: Any) -> dict[str, Any]:
        result = await self.core.apply_menu_item(item, value)
        return result.as_dict()


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    app: MobileServer


class _Handler(BaseHTTPRequestHandler):
    server_version = "VesperaPocket/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> MobileServer:
        return self.server.app  # type: ignore[attr-defined]

    # -- routing ------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        self._dispatch("POST")

    def do_OPTIONS(self) -> None:  # noqa: N802 - http.server API
        self._json(405, {"error": "cross-origin requests are not enabled"})

    def _dispatch(self, method: str) -> None:
        try:
            path = urlsplit(self.path).path
            if method == "GET":
                self._get(path)
            else:
                self._post(path)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:  # pragma: no cover - defensive
            log.exception("mobile request failed")
            self._json(500, {"error": "internal error"})

    def _get(self, path: str) -> None:
        asset = _ASSETS.get(path)
        if asset is not None:
            body, content_type = asset
            self._send(200, body, content_type, cache="public, max-age=300")
            return
        if path == "/api/status":
            if not self._authorized():
                return
            try:
                self._json(200, self.app.bridge.status())
            except TimeoutError:
                self._json(504, {"error": "the core did not answer in time"})
            except RuntimeError as exc:
                self._json(503, {"error": str(exc)})
            return
        self._json(404, {"error": "not found"})

    def _post(self, path: str) -> None:
        if path == "/api/pair":
            self._pair()
            return
        if path not in {"/api/chat", "/api/menu"}:
            self._json(404, {"error": "not found"})
            return
        if not self._authorized():
            return
        body = self._body()
        if body is None:
            return
        try:
            if path == "/api/chat":
                self._chat(body)
            else:
                self._menu(body)
        except TimeoutError:
            self._json(504, {"error": "the core is busy; try again"})
        except RuntimeError as exc:
            self._json(503, {"error": str(exc)})

    # -- endpoints ----------------------------------------------------------
    def _pair(self) -> None:
        address = self.client_address[0]
        if self.app.gate.locked(address):
            self._json(429, {"error": "too many attempts; wait a minute"})
            return
        body = self._body()
        if body is None:
            return
        token = self.app.gate.unlock(str(body.get("code", "")), address)
        if token is None:
            self._json(401, {"error": "wrong pairing code"})
            return
        self._json(200, {"token": token})

    def _chat(self, body: Mapping[str, Any]) -> None:
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            self._json(400, {"error": "text is required"})
            return
        if len(text) > 4000:
            self._json(400, {"error": "text is too long"})
            return
        self._json(200, self.app.bridge.chat(text.strip()))

    def _menu(self, body: Mapping[str, Any]) -> None:
        item = body.get("item")
        if not isinstance(item, str) or item not in MOBILE_MENU_ITEMS:
            self._json(400, {"error": "unsupported menu item"})
            return
        self._json(200, self.app.bridge.menu(item, body.get("value")))

    # -- plumbing -----------------------------------------------------------
    def _body(self) -> dict[str, Any] | None:
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._json(415, {"error": "application/json required"})
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json(400, {"error": "invalid Content-Length"})
            return None
        if length <= 0:
            self._json(400, {"error": "body is required"})
            return None
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._json(413, {"error": "request body is too large"})
            return None
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json(400, {"error": "invalid JSON"})
            return None
        if not isinstance(payload, dict):
            self._json(400, {"error": "body must be a JSON object"})
            return None
        return payload

    def _authorized(self) -> bool:
        token = self.headers.get("X-Vespera-Token")
        if not token:
            header = self.headers.get("Authorization") or ""
            if header.lower().startswith("bearer "):
                token = header[7:].strip()
        if self.app.gate.verify(token):
            return True
        self._json(401, {"error": "pair this device first"})
        return False

    def _json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", cache="no-store")

    def _send(self, status: int, body: bytes, content_type: str, *, cache: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            for name, value in _SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        log.debug("mobile %s - %s", self.address_string(), format % args)


_SECURITY_HEADERS: Mapping[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


class MobileServer:
    """Owns the LAN listener and its pairing gate."""

    def __init__(
        self,
        bridge: MobileBridge | Any,
        *,
        host: str = "0.0.0.0",
        port: int = MOBILE_DEFAULT_PORT,
        gate: PairingGate | None = None,
    ) -> None:
        self.bridge = bridge
        self.gate = gate or PairingGate()
        self._httpd = _Server((host, port), _Handler)
        self._httpd.app = self
        self.host = str(self._httpd.server_address[0])
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def pairing_code(self) -> str:
        return self.gate.code

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="vespera-pocket",
            daemon=True,
        )
        self._thread.start()
        log.info("Vespera Pocket listening on %s:%d", self.host, self.port)

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        thread.join(timeout=3.0)
        self._thread = None
        log.info("Vespera Pocket stopped")

    def lan_url(self) -> str | None:
        """Best-effort LAN URL; the UDP connect sends no packets."""

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("192.0.2.1", 9))
                address = probe.getsockname()[0]
        except OSError:
            return None
        if not address or address.startswith("127."):
            return None
        return f"http://{address}:{self.port}"

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "host": self.host,
            "port": self.port,
            "paired_devices": len(self.gate._tokens),  # noqa: SLF001 - diagnostics only
        }


# ---------------------------------------------------------------------------
# embedded mobile app
# ---------------------------------------------------------------------------
INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, maximum-scale=1">
<meta name="theme-color" content="#141017">
<meta name="description" content="Vespera Pocket: a local phone client for your desktop companion.">
<title>Vespera Pocket</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/app.css">
</head>
<body>
<main id="pair" class="screen">
  <section class="card">
    <p class="eyebrow">Vespera Pocket</p>
    <h1>Pair with your PC</h1>
    <p class="muted">Start <code>vespera-core --mobile</code> on the desktop, then type the
      six-digit code it prints. The phone never talks to the internet.</p>
    <form id="pair-form" autocomplete="off">
      <label for="code">Pairing code</label>
      <input id="code" name="code" inputmode="numeric" pattern="[0-9]*" maxlength="6"
             autocomplete="one-time-code" placeholder="000000" required>
      <button type="submit">Connect</button>
    </form>
    <p id="pair-error" class="error" role="alert"></p>
  </section>
</main>
<main id="app" class="screen hidden">
  <header class="bar">
    <div>
      <p class="eyebrow" id="tier">local</p>
      <h1 id="name">Vespera</h1>
    </div>
    <div class="bar-right">
      <span id="status-dot" class="dot" aria-label="connected"></span>
      <button id="forget" class="ghost" type="button">Unpair</button>
    </div>
  </header>
  <section class="chips" id="chips" aria-live="polite"></section>
  <section id="log" class="log" aria-live="polite"></section>
  <form id="chat-form" class="composer">
    <label class="sr-only" for="text">Message</label>
    <textarea id="text" rows="1" placeholder="Say something…" enterkeyhint="send"></textarea>
    <button type="submit">Send</button>
  </form>
  <nav class="quick" id="quick" aria-label="Quick settings"></nav>
  <p class="footnote">Text-only on the phone. Voice and the avatar render on the PC.</p>
</main>
<div id="toast" class="toast hidden" role="status"></div>
<script src="/app.js" defer></script>
</body>
</html>
"""

APP_CSS = """:root {
  color-scheme: dark;
  --bg: #141017;
  --card: #1d1824;
  --line: #322a3d;
  --text: #f4edf7;
  --muted: #a99ab5;
  --rose: #ff7a9c;
  --amber: #ffc27a;
  --ok: #7ee0b0;
  --bad: #ff7b7b;
  font-family: ui-rounded, "Segoe UI", system-ui, -apple-system, sans-serif;
}
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; background: var(--bg); color: var(--text); }
body { overscroll-behavior: none; }
.screen { display: flex; flex-direction: column; min-height: 100dvh; }
.hidden { display: none !important; }
.eyebrow {
  margin: 0 0 2px; font-size: 11px; letter-spacing: .16em; text-transform: uppercase;
  color: var(--rose);
}
h1 { margin: 0; font-size: 24px; font-weight: 650; letter-spacing: -.01em; }
.muted { color: var(--muted); line-height: 1.5; font-size: 14px; }
.card {
  margin: auto; width: min(420px, calc(100% - 32px)); padding: 24px;
  background: var(--card); border: 1px solid var(--line); border-radius: 20px;
  box-shadow: 0 24px 60px rgba(0, 0, 0, .45);
}
label { display: block; margin: 18px 0 6px; font-size: 13px; color: var(--muted); }
input, textarea, button { font: inherit; }
input {
  width: 100%; padding: 14px 16px; font-size: 24px; letter-spacing: .35em;
  text-align: center; color: var(--text); background: #120e18;
  border: 1px solid var(--line); border-radius: 12px;
}
button {
  border: 0; border-radius: 12px; padding: 13px 18px; font-weight: 600;
  color: #1a0d14; background: linear-gradient(135deg, var(--rose), var(--amber));
}
button:disabled { opacity: .5; }
form { display: flex; gap: 10px; margin-top: 10px; }
form#pair-form { flex-direction: column; align-items: stretch; }
.error { min-height: 20px; margin: 10px 0 0; color: var(--bad); font-size: 13px; }
.bar {
  display: flex; align-items: center; justify-content: space-between;
  padding: calc(14px + env(safe-area-inset-top)) 18px 12px;
  border-bottom: 1px solid var(--line);
}
.bar-right { display: flex; align-items: center; gap: 8px; }
.dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ok); }
.dot.off { background: var(--bad); }
.ghost { background: none; border: 1px solid var(--line); color: var(--muted); padding: 8px 12px; font-weight: 500; }
.chips { display: flex; gap: 8px; padding: 12px 18px 4px; overflow-x: auto; }
.chip {
  flex: 0 0 auto; padding: 6px 10px; border-radius: 999px; font-size: 12px;
  color: var(--muted); background: var(--card); border: 1px solid var(--line);
}
.log { flex: 1; overflow-y: auto; padding: 14px 18px 8px; display: flex; flex-direction: column; gap: 10px; }
.bubble { max-width: 84%; padding: 11px 14px; border-radius: 16px; line-height: 1.45; font-size: 15px; overflow-wrap: anywhere; }
.bubble.her { align-self: flex-start; background: var(--card); border: 1px solid var(--line); border-bottom-left-radius: 5px; }
.bubble.me { align-self: flex-end; background: linear-gradient(135deg, #4a2a3a, #3a2430); border-bottom-right-radius: 5px; }
.bubble .meta { display: block; margin-top: 5px; font-size: 10px; color: var(--muted); letter-spacing: .08em; text-transform: uppercase; }
.typing { color: var(--muted); font-size: 13px; padding-left: 4px; }
.composer {
  margin: 0; padding: 10px 14px calc(10px + env(safe-area-inset-bottom));
  border-top: 1px solid var(--line); background: #120e18;
}
textarea {
  flex: 1; resize: none; max-height: 140px; padding: 12px 14px; color: var(--text);
  background: var(--card); border: 1px solid var(--line); border-radius: 14px; font-size: 16px;
}
.quick { display: flex; gap: 8px; padding: 0 14px 10px; overflow-x: auto; background: #120e18; }
.quick button {
  flex: 0 0 auto; padding: 9px 13px; font-size: 13px; background: var(--card);
  color: var(--text); border: 1px solid var(--line);
}
.quick button.on { border-color: var(--rose); color: var(--rose); }
.footnote { margin: 0; padding: 0 18px calc(12px + env(safe-area-inset-bottom)); font-size: 11px; color: var(--muted); background: #120e18; }
.toast {
  position: fixed; left: 16px; right: 16px; bottom: calc(88px + env(safe-area-inset-bottom));
  padding: 12px 14px; border-radius: 12px; background: #2a1f33; border: 1px solid var(--line);
  font-size: 13px; text-align: center; box-shadow: 0 12px 30px rgba(0, 0, 0, .4);
}
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
@media (prefers-reduced-motion: no-preference) {
  .bubble { animation: rise .18s ease-out; }
  @keyframes rise { from { transform: translateY(6px); opacity: .4; } }
}
"""

APP_JS = """const TOKEN_KEY = "vespera.pocket.token";
let token = localStorage.getItem(TOKEN_KEY) || "";
const $ = (id) => document.getElementById(id);

const QUICK = [
  { item: "antics", label: "Antics", permission: "desktop_antics" },
  { item: "subtitles", label: "Subtitles", permission: null },
  { item: "screen_vision", label: "Vision", permission: "screen_vision" },
  { item: "pause_music", label: "Music", permission: "pause_music" }
];

let latest = null;
let busy = false;

function toast(message) {
  const node = $("toast");
  node.textContent = message;
  node.classList.remove("hidden");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.add("hidden"), 3200);
}

function forget() {
  token = "";
  localStorage.removeItem(TOKEN_KEY);
  $("app").classList.add("hidden");
  $("pair").classList.remove("hidden");
}

async function api(path, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  if (token) headers["X-Vespera-Token"] = token;
  const response = await fetch(path, Object.assign({}, options, { headers }));
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) {
    forget();
    throw new Error("Pairing expired. Enter the code from the PC again.");
  }
  if (!response.ok) throw new Error(data.error || "Request failed (" + response.status + ")");
  return data;
}

function bubble(text, mine, meta) {
  const node = document.createElement("div");
  node.className = "bubble " + (mine ? "me" : "her");
  node.textContent = text;
  if (meta) {
    const tag = document.createElement("span");
    tag.className = "meta";
    tag.textContent = meta;
    node.appendChild(tag);
  }
  $("log").appendChild(node);
  $("log").scrollTop = $("log").scrollHeight;
  return node;
}

function renderStatus(data) {
  latest = data;
  $("name").textContent = data.name || "Vespera";
  $("tier").textContent = (data.tier || "local").replace(/_/g, " ");
  $("status-dot").classList.toggle("off", !data.started);
  const chips = $("chips");
  chips.textContent = "";
  const values = [
    data.tone ? "tone: " + data.tone : null,
    "tier " + (data.intimacy_tier ?? 0),
    (data.turns ?? 0) + " turns",
    "idle " + Math.round(data.idle_seconds ?? 0) + "s"
  ];
  values.filter(Boolean).forEach((value) => {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = value;
    chips.appendChild(chip);
  });
  renderQuick();
}

function renderQuick() {
  const nav = $("quick");
  if (!latest) return;
  nav.textContent = "";
  QUICK.forEach((action) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = action.label;
    let on = false;
    if (action.permission && latest.permissions) on = Boolean(latest.permissions[action.permission]);
    if (action.item === "subtitles" && latest.permissions) on = true;
    button.classList.toggle("on", on);
    button.addEventListener("click", () => toggle(action, button));
    nav.appendChild(button);
  });
}

async function toggle(action, button) {
  if (!latest || busy) return;
  busy = true;
  button.disabled = true;
  try {
    let value = null;
    if (action.permission) value = !latest.permissions[action.permission];
    const result = await api("/api/menu", {
      method: "POST",
      body: JSON.stringify({ item: action.item, value })
    });
    if (result.handled === false) toast(result.message || "That change was refused.");
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
    busy = false;
  }
}

async function refresh() {
  if (!token) return;
  try {
    renderStatus(await api("/api/status"));
  } catch (error) {
    $("status-dot").classList.add("off");
  }
}

async function send(text) {
  if (!text.trim() || busy) return;
  busy = true;
  $("text").value = "";
  $("text").style.height = "auto";
  bubble(text, true, null);
  const typing = document.createElement("div");
  typing.className = "typing";
  typing.textContent = "Vespera is thinking…";
  $("log").appendChild(typing);
  $("log").scrollTop = $("log").scrollHeight;
  try {
    const result = await api("/api/chat", { method: "POST", body: JSON.stringify({ text }) });
    typing.remove();
    bubble(result.reply, false, result.emotion + " · " + result.language);
    refresh();
  } catch (error) {
    typing.remove();
    bubble(error.message, false, "error");
  } finally {
    busy = false;
  }
}

function showApp() {
  $("pair").classList.add("hidden");
  $("app").classList.remove("hidden");
  if (!$("log").childElementCount) {
    bubble("You're on the phone. The desktop is listening.", false, "vespera pocket");
  }
  refresh();
}

function boot() {
  if (token) showApp();
  setInterval(refresh, 15000);
  $("forget").addEventListener("click", forget);
  $("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    send($("text").value);
  });
  $("text").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send($("text").value);
    }
  });
  $("text").addEventListener("input", (event) => {
    const field = event.target;
    field.style.height = "auto";
    field.style.height = Math.min(field.scrollHeight, 140) + "px";
  });
  $("pair-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const code = $("code").value.trim();
    $("pair-error").textContent = "";
    try {
      const response = await fetch("/api/pair", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code })
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.error || "Wrong pairing code");
      token = data.token;
      localStorage.setItem(TOKEN_KEY, token);
      showApp();
    } catch (error) {
      $("pair-error").textContent = error.message;
    }
  });
}

document.addEventListener("DOMContentLoaded", boot);
"""

MANIFEST_JSON = (
    '{"name":"Vespera Pocket","short_name":"Vespera","start_url":"/",'
    '"display":"standalone","background_color":"#141017","theme_color":"#141017",'
    '"description":"Local phone client for your desktop companion.",'
    '"icons":[{"src":"/icon.svg","sizes":"any","type":"image/svg+xml","purpose":"any"}]}'
)

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">
<rect width="192" height="192" rx="42" fill="#141017"/>
<path d="M96 34c-23 0-42 19-42 42 0 13 6 25 16 33-3 5-5 11-5 17 0 18 15 32 33 32 10 0 19-4 25-11-27-4-47-27-47-55 0-21 12-39 30-48-3-1-7-2-10-2z" fill="#ff7a9c"/>
<circle cx="126" cy="118" r="17" fill="#ffc27a"/>
<circle cx="126" cy="118" r="7" fill="#141017"/>
</svg>
"""

_ASSETS: dict[str, tuple[bytes, str]] = {
    "/": (INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8"),
    "/index.html": (INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8"),
    "/app.css": (APP_CSS.encode("utf-8"), "text/css; charset=utf-8"),
    "/app.js": (APP_JS.encode("utf-8"), "application/javascript; charset=utf-8"),
    "/manifest.webmanifest": (MANIFEST_JSON.encode("utf-8"), "application/manifest+json"),
    "/icon.svg": (ICON_SVG.encode("utf-8"), "image/svg+xml"),
}


def default_assets_directory() -> Path:
    """Where a future host-specific asset bundle would live (unused today)."""

    return Path(__file__).resolve().parent.parent / "mobile"
