# Wire protocols

Three links exist in Vespera, and all three are local:

| Link | Transport | Default endpoint | Authenticated by |
| --- | --- | --- | --- |
| core ↔ overlay host | WebSocket | `ws://127.0.0.1:8788` | the loopback bind plus peer-address check |
| core ↔ phone | HTTP/1.1 | `http://<lan-ip>:8790` | six-digit pairing → bearer token |
| core ↔ watchdog | named pipe | `\\.\pipe\VesperaCoreHeartbeat` | Windows ACLs (LOCAL SYSTEM ↔ user) |

Nothing in the tree dials outward. `brain.llm.assert_loopback` refuses a non-loopback
Ollama host, and there is no other HTTP client.

---

## 1. Overlay protocol (v1)

One JSON object per WebSocket text frame, capped at 64 KiB. A message the core
cannot parse is logged and dropped; it never takes the bridge down.

Envelope:

```json
{"v": 1, "type": "avatar.viseme", "...": "…"}
```

| Field | Type | Notes |
| --- | --- | --- |
| `v` | int | protocol major. A host that does not speak `1` is rejected at `host.hello` |
| `type` | string | `<namespace>.<name>`, namespaces `overlay`, `avatar`, `host`, `menu` |
| `id` | string | optional correlation id, echoed in replies where it matters |

### Core → host

| Type | Purpose | Notable payload |
| --- | --- | --- |
| `overlay.configure` | window geometry, scale, always-on-top, click-through, fps | resolution, fps, monitor, scale |
| `overlay.menu` | the current menu state so the host can draw its right-click menu | the `as_menu_state()` projection |
| `overlay.quit` | ordered shutdown of the renderer | optional reason |
| `avatar.frame` | 60 Hz channel packet: blendshapes, gaze, shader uniforms | 52 ARKit weights + extras |
| `avatar.viseme` | mouth shape and RMS envelope for the current TTS chunk | viseme id, weight, time |
| `avatar.hitmask` | coarse interaction mask so the host can route clicks | cells + hotspot classes |

### Host → core

| Type | Purpose | Notable payload |
| --- | --- | --- |
| `host.hello` | handshake, declares protocol version and renderer info | `v`, host name, resolution, fps |
| `menu.open` | the user right-clicked the avatar | screen position, peer id |
| `menu.select` | a menu item was chosen | `item`, optional `value`, `peer` |

`menu.select` accepts an optional `value` for sliders and choices (`fps: 120`,
`outfit: {"id": "date_dress"}`, `tsundere: 0.4`). The core applies it through
`MenuController`, persists only the changed keys, and re-sends `overlay.menu`.

Delivery is a broadcast to every connected peer; `OverlayServer.send()` returns
the accepted count. `channel.sent` is diagnostic history, not the delivery path.

### Failure behaviour

| Situation | Result |
| --- | --- |
| host disconnects | the core keeps its state; the host reconnects every 2 s |
| unknown `type` | logged at debug, frame dropped |
| oversized frame | 64 KiB cap enforced before parse |
| non-loopback peer | connection refused at accept time |
| kill-switch engaged | `overlay.quit`, then the process tree is closed |

---

## 2. Phone protocol (Pocket)

Plain HTTP/1.1, no TLS, **LAN only**. The full route table lives in
[POCKET.md](POCKET.md#5-http-surface); this section is the contract.

### Pairing

```
POST /api/pair          {"code": "418203"}
200 {"token": "…"}      Set-Cookie: none — the client stores the token itself
400 {"error": "bad code"}
429 {"error": "too many attempts"}
```

* the code is six digits, printed once at startup, and rotates on every restart;
* comparisons are constant-time (`secrets.compare_digest`);
* eight failures per 60 s per client address locks that address out;
* a successful pair issues one token, valid for seven days.

### Authenticated calls

Every other API call must send `X-Vespera-Token`. A missing, malformed or expired
token returns `401 {"error": "unauthorized"}`, and the client drops to the pairing
screen instead of retrying in a loop.

| Guard | Implementation |
| --- | --- |
| Method allowlist | `GET` for shell and icons, `POST` for `/api/*`, `OPTIONS` answered without CORS approval |
| Content type | `application/json` required for POST bodies |
| Body size | 8 KiB ceiling, rejected before JSON parsing |
| CORS | no `Access-Control-Allow-Origin` is ever sent, so a web page on the phone cannot read a reply |
| Response cache | `no-store` on `/api/*`; long-lived cache for the static shell, which is fixed per build |
| Status payload | curated fields only — never a filesystem path, token or model path |

Threading: the HTTP server is a `ThreadingHTTPServer`; every request is marshalled
onto the core's asyncio loop by `MobileBridge` with `run_coroutine_threadsafe`,
so SQLite and the persona state stay single-threaded.

---

## 3. Watchdog heartbeat

`\\.\pipe\VesperaCoreHeartbeat`, one JSON line per beat, every 500 ms:

```json
{"seq": 4127, "pid": 8120, "state": "running", "tier": "tier_1_16gb_8vram"}
```

Three missed beats raise one `WATCHDOG_HEARTBEAT_LOST` event and trigger a restart
with exponential backoff. The monitor re-arms on the next beat, so a single slow
frame cannot cause a restart loop. Four Task Scheduler entries (startup, logon,
unlock, resume) exist as a backstop for a stopped service.

---

## 4. Shared memory (optional fast path)

For high-rate viseme streams a named mapping carries length-prefixed frames:

```
<uint32 length><uint32 sequence><utf-8 JSON>
```

A reader compares `sequence` and skips a torn frame; dropping one animation frame
is correct, so there is no retry. Sockets stay the default path — shared memory is
for hosts that measure jitter, not a requirement.

---

## 5. Versioning policy

* The overlay protocol is versioned by the `v` field. Additive fields do not bump
  it; a rename or a semantic change does.
* A host that reports an unsupported `v` is disconnected with a logged reason
  rather than being served a best-effort stream.
* The Pocket API is versioned by path (`/api/…`). A breaking change moves to
  `/api/v2/…` and the old route keeps working for one release.
* Event types on the internal bus are not a public contract; the bus is internal
  to the process.

Field-level truth for every message is the code: `core/ipc.py` (transport and
menu routing), `avatar_3d/overlay.py` (frame and envelope shapes),
`core/mobile.py` (phone routes).
