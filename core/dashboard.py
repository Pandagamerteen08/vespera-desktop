"""Vespera's local dashboard — the operator's view of a running companion.

The phone client (:mod:`core.mobile`) is a *remote* control: it lives on the LAN,
pairs with a code and can change settings. This module is the opposite: a
read-only panel bound to loopback that the owner opens in a browser on the same
machine to watch her breathe — relationship axes, focus, VRAM, memory counts and
the mood journal.

Security posture, in one paragraph, because the whole design follows from it:

* the listener refuses any host that is not loopback, and each request is checked
  again against ``client_address`` — that address check *is* the authentication
  model, which is why this server must never be bound to ``0.0.0.0``;
* there are no write routes, no menu actions, no chat, no file picker, and no
  request body is parsed;
* every response carries a strict Content-Security-Policy, ``nosniff`` and
  ``no-store``, and the page is three embedded constants — no CDN, no webfont, no
  image from the network, so it works with the network cable unplugged;
* the status payload comes from the core and is treated as untrusted data: it is
  size-capped at 64 KiB and rendered through ``textContent`` only, never
  ``innerHTML``.

Nothing here writes to disk or changes state. If the core is not running, the page
shows a stale timestamp and a red dot; it does not retry aggressively.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DASHBOARD_PORT = 8791
MAX_PAYLOAD_BYTES = 64 * 1024
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LOOPBACK_PREFIXES = ("127.", "::1", "::ffff:127.")

_SECURITY_HEADERS: Mapping[str, str] = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def is_loopback_host(host: str) -> bool:
    """True when ``host`` is a loopback bind name (never ``0.0.0.0``)."""

    return host.strip().lower() in LOOPBACK_HOSTS


def is_loopback_address(address: str) -> bool:
    """True when a peer address belongs to this machine."""

    return address.startswith(LOOPBACK_PREFIXES)


# ---------------------------------------------------------------------------
# embedded front end (no files on disk, no network assets)
# ---------------------------------------------------------------------------
INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Vespera — dashboard</title>
<link rel="stylesheet" href="/app.css">
</head>
<body>
<header>
  <div>
    <p class="eyebrow">local operator view</p>
    <h1 id="name">Vespera</h1>
    <p class="sub" id="tier">reading the core…</p>
  </div>
  <div class="state">
    <span id="dot" class="dot"></span>
    <span id="state">connecting</span>
  </div>
</header>
<main>
  <section class="grid" id="cards"></section>
  <section class="panel">
    <h2>mood journal</h2>
    <pre id="journal">No journal yet. She writes one at the end of a day she actually spent with you.</pre>
  </section>
</main>
<footer>loopback only · read-only · refreshes every 2 s · <span id="stamp">—</span></footer>
<script src="/app.js"></script>
</body>
</html>
"""

APP_CSS = """:root {
  color-scheme: dark;
  --bg: #141017; --panel: #1d1824; --line: #322a3d;
  --text: #f4edf7; --muted: #a99ab5;
  --rose: #ff7a9c; --amber: #ffc27a; --ok: #7ee0b0; --bad: #ff7b7b; --sky: #7fb4ff;
  font-family: ui-sans-serif, system-ui, "Segoe UI", -apple-system, sans-serif;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); }
header {
  display: flex; align-items: flex-end; justify-content: space-between; gap: 16px;
  padding: 28px 32px 18px; border-bottom: 1px solid var(--line);
}
.eyebrow { margin: 0 0 4px; font-size: 11px; letter-spacing: .18em; text-transform: uppercase; color: var(--rose); }
h1 { margin: 0; font-size: 26px; letter-spacing: -.01em; }
h2 { margin: 0 0 12px; font-size: 13px; letter-spacing: .14em; text-transform: uppercase; color: var(--muted); }
.sub { margin: 4px 0 0; font-size: 12.5px; color: var(--muted); }
.state { display: flex; align-items: center; gap: 8px; font-size: 12.5px; color: var(--muted); }
.dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ok); }
.dot.off { background: var(--bad); }
main { padding: 22px 32px 40px; display: grid; gap: 22px; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 16px; }
.card { background: var(--panel); border: 1px solid var(--line); border-radius: 16px; padding: 16px 18px; }
.card h3 { margin: 0 0 10px; font-size: 12px; letter-spacing: .12em; text-transform: uppercase; color: var(--rose); }
.row { display: flex; justify-content: space-between; gap: 12px; font-size: 13px; padding: 3px 0; }
.row span:first-child { color: var(--muted); }
.row span:last-child { font-variant-numeric: tabular-nums; }
.panel { background: var(--panel); border: 1px solid var(--line); border-radius: 16px; padding: 18px 20px; }
pre { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; line-height: 1.55; color: var(--text); }
footer { padding: 0 32px 28px; font-size: 11.5px; color: var(--muted); }
@media (max-width: 560px) { header, main, footer { padding-left: 18px; padding-right: 18px; } }
"""

APP_JS = """const $ = (id) => document.getElementById(id);
const AXES = ["affection", "trust", "possessiveness", "jealousy", "irritation_anger", "tsundere_defensiveness"];
let failures = 0;

function card(title, rows) {
  const wrap = document.createElement("section");
  wrap.className = "card";
  const heading = document.createElement("h3");
  heading.textContent = title;
  wrap.appendChild(heading);
  rows.forEach((pair) => {
    const row = document.createElement("div");
    row.className = "row";
    const label = document.createElement("span");
    label.textContent = pair[0];
    const value = document.createElement("span");
    value.textContent = pair[1];
    row.appendChild(label);
    row.appendChild(value);
    wrap.appendChild(row);
  });
  return wrap;
}

function text(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : value.toFixed(2);
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "object") return Object.keys(value).length + " fields";
  return String(value);
}

function render(data) {
  $("name").textContent = data.name || "Vespera";
  $("tier").textContent = (data.tier || "unknown tier") + " · " + (data.started ? "running" : "stopped");
  $("dot").classList.toggle("off", !data.started);
  $("state").textContent = data.started ? "live" : "core not started";

  const cards = [];
  const relationship = data.relationship || {};
  const axes = relationship.axes || {};
  cards.push(card("relationship", [
    ["tone", text(relationship.tone)],
    ["bond", text(relationship.bond)],
    ["tier", text(relationship.intimacy_tier)],
    ...AXES.filter((axis) => axis in axes).map((axis) => [axis.replace(/_/g, " "), text(axes[axis])])
  ]));

  const focus = data.focus || {};
  cards.push(card("attention", [
    ["activity", text(focus.activity)],
    ["in this app", text(focus.seconds) + (focus.seconds ? " s" : "")],
    ["fragmentation", text(focus.fragmentation)],
    ["interruption budget", text(focus.interruption_budget)]
  ]));

  const vram = data.vram || {};
  cards.push(card("vram", [
    ["used", text(vram.used_mb) + " MB"],
    ["ceiling", text(vram.ceiling_mb) + " MB"],
    ["headroom", text(vram.headroom_mb) + " MB"],
    ["pressure", text(vram.pressure)]
  ]));

  const memory = data.memory || {};
  cards.push(card("memory", Object.keys(memory).slice(0, 6).map((key) => [key.replace(/_/g, " "), text(memory[key])])));

  const session = data.session || {};
  cards.push(card("session", [
    ["turns", text(session.turns)],
    ["idle", text(data.idle_seconds) + " s"],
    ["affect", text((data.affect || {}).interaction)],
    ["confidence", text((data.affect || {}).confidence)]
  ]));

  const grid = $("cards");
  grid.textContent = "";
  cards.forEach((node) => grid.appendChild(node));
  $("stamp").textContent = "updated " + new Date().toLocaleTimeString();
}

async function refresh() {
  try {
    const response = await fetch("/api/status", { cache: "no-store" });
    if (!response.ok) throw new Error("status " + response.status);
    render(await response.json());
    failures = 0;
  } catch (error) {
    failures += 1;
    $("dot").classList.add("off");
    $("state").textContent = "unreachable (" + failures + ")";
  }
  try {
    const response = await fetch("/api/journal", { cache: "no-store" });
    if (response.ok) {
      const body = await response.json();
      if (body && typeof body.markdown === "string" && body.markdown.trim()) {
        $("journal").textContent = body.markdown;
      }
    }
  } catch (error) { /* the journal is optional */ }
}

function boot() {
  refresh();
  setInterval(refresh, 2000);
}

document.addEventListener("DOMContentLoaded", boot);
"""


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    app: DashboardServer


class _Handler(BaseHTTPRequestHandler):
    server_version = "VesperaDashboard/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> DashboardServer:
        return self.server.app  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self._dispatch()

    def do_HEAD(self) -> None:  # noqa: N802 - http.server API
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        self.app._count()
        self._json(405, {"error": "this dashboard is read-only"})

    do_PUT = do_POST  # noqa: N815 - stdlib dispatch names
    do_DELETE = do_POST  # noqa: N815 - stdlib dispatch names
    do_PATCH = do_POST  # noqa: N815 - stdlib dispatch names

    def _dispatch(self) -> None:
        self.app._count()
        if not is_loopback_address(self.client_address[0]):
            # The address check is the authentication model. A proxy in front of
            # this port would make the check meaningless, hence loopback-only.
            self._json(403, {"error": "loopback clients only"})
            return
        path = urlsplit(self.path).path
        if path == "/":
            self._body(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/app.css":
            self._body(APP_CSS.encode("utf-8"), "text/css; charset=utf-8")
            return
        if path == "/app.js":
            self._body(APP_JS.encode("utf-8"), "application/javascript; charset=utf-8")
            return
        if path == "/api/status":
            self._status()
            return
        if path == "/api/journal":
            self._journal()
            return
        self._json(404, {"error": "not found"})

    def _status(self) -> None:
        try:
            payload = dict(self.app.snapshot())
        except Exception:
            log.exception("dashboard snapshot failed")
            self._json(500, {"error": "the core could not produce a status"})
            return
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        if len(body) > MAX_PAYLOAD_BYTES:
            self._json(
                200,
                {
                    "truncated": True,
                    "error": f"status exceeded {MAX_PAYLOAD_BYTES} bytes",
                    "started": bool(payload.get("started", False)),
                },
            )
            return
        self._body(body, "application/json; charset=utf-8")

    def _journal(self) -> None:
        journal = self.app.journal
        if journal is None:
            self._json(404, {"error": "no journal configured"})
            return
        try:
            markdown = str(journal.digest(days=7))
        except Exception:
            log.exception("journal digest failed")
            self._json(500, {"error": "the journal could not be read"})
            return
        self._json(200, {"markdown": markdown[:MAX_PAYLOAD_BYTES]})

    # -- plumbing -----------------------------------------------------------
    def _json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._body(body, "application/json; charset=utf-8", status=status)

    def _body(self, body: bytes, content_type: str, *, status: int = 200) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in _SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        log.debug("dashboard %s - %s", self.address_string(), format % args)


# ---------------------------------------------------------------------------
# public server
# ---------------------------------------------------------------------------
class DashboardServer:
    """A read-only loopback panel over a snapshot callable."""

    def __init__(
        self,
        snapshot: Callable[[], Mapping[str, Any]],
        *,
        host: str = "127.0.0.1",
        port: int = DASHBOARD_PORT,
        journal: Any | None = None,
        title: str = "Vespera",
    ) -> None:
        if not is_loopback_host(host):
            raise ValueError(
                f"refusing to bind the dashboard to {host!r}: loopback only "
                "(127.0.0.1, localhost or ::1)"
            )
        if not callable(snapshot):
            raise TypeError("snapshot must be callable")
        self.snapshot = snapshot
        self.host = host
        self.port = int(port)
        self.journal = journal
        self.title = title
        self._httpd: _Server | None = None
        self._thread: threading.Thread | None = None
        self._requests = 0
        self._lock = threading.Lock()

    # -- lifecycle ----------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in {"localhost", "::1"} else self.host
        return f"http://{host}:{self.port}"

    def start(self) -> None:
        if self.running:
            return
        if self._httpd is None:
            try:
                self._httpd = _Server((self.host, self.port), _Handler)
            except OSError as exc:
                raise OSError(
                    f"cannot bind the dashboard to {self.host}:{self.port} ({exc}); "
                    "close the process using that port or pass --dashboard-port"
                ) from exc
            self._httpd.app = self
            self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="vespera-dashboard",
            daemon=True,
        )
        self._thread.start()
        log.info("dashboard listening on %s", self.url)

    def stop(self) -> None:
        thread, httpd = self._thread, self._httpd
        self._thread = None
        if httpd is None:
            return
        if thread is not None:
            httpd.shutdown()
        httpd.server_close()
        if thread is not None:
            thread.join(timeout=3.0)
        self._httpd = None
        log.info("dashboard stopped")

    def _count(self) -> None:
        with self._lock:
            self._requests += 1

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "host": self.host,
            "port": self.port,
            "url": self.url,
            "requests": self._requests,
        }
