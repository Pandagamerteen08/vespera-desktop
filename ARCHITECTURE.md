# Vespera architecture

## 1. Process model

| Process | Privilege | Lifetime | Responsibility |
| --- | --- | --- | --- |
| `VesperaCore.exe` | standard user | restarted by watchdog | event bus, AI orchestration, memory, TTS/STT, vision, desktop actions |
| `VesperaOverlay.exe` | standard user | restarted by core | transparent 3D window, VRM rendering, input regions |
| `VesperaWatchdogService` | LOCAL SYSTEM | auto-start, 1 s restart | 500 ms heartbeat supervision, relaunch core |
| Task Scheduler entries | SYSTEM, highest | boot/logon/unlock/resume | resilience backstop if the service is stopped |

Only the core makes policy decisions. The overlay renders, the watchdog
supervises, and the installer configures persistence. The kill-switch is handled
by the core but also closes the overlay, so a hung renderer cannot trap the user.

## 2. Layering rules

```
config ──► core ◄── brain
             ▲
    voice ───┤
 vision_desktop ────┤
    avatar_3d ──────┘
```

* `core` imports nothing from subsystems at module import time. Optional layers
  are attached in `VesperaCore._attach_optional_subsystems()` behind `try/except`.
* Subsystems import `core.events` / `core.permissions` and publish canonical
  event types only.
* `avatar_3d` expression/wardrobe/hit-test logic is pure Python; the renderer is
  a replaceable host.
* All third-party imports that need a GPU, device or Windows API are lazy.

This is what makes the test suite runnable on a Linux CI runner with no hardware.

### Runtime wiring

`VesperaCore._wire_runtime_layer()` is the only place that connects mutable
policy to live subsystems:

| Component | File | Responsibility |
| --- | --- | --- |
| `SettingsStore` | `core/settings.py` | validated overrides, atomic JSON, change subscription |
| `ActionRouter` | `core/router.py` | kill-switch → permission ladder → cooldown → handler → audit |
| `MenuController` | `core/menu.py` | maps every menu item id to settings and live objects |
| `SessionTracker` | `core/session.py` | turns, idle time, interruptions, proactive counts |
| `AvatarRuntime` | `core/avatar_runtime.py` | expression clock plus frame/viseme pushes |
| `VisionRuntime` | `core/vision_runtime.py` | window polling and rate-limited VLM scans |
| `MobileServer` | `core/mobile.py` | optional LAN phone client with token pairing |

A settings change applies in-process immediately (permissions, antics enablement,
voice language) and publishes `SETTINGS_UPDATED`. A hardware-tier change is
recorded but takes effect on the next start, because GPU residency is already
allocated. Proactive intents are not published as advice: the orchestrator runs
their action ids through `ActionRouter`, and the outcome list travels with the
`PROACTIVE_ACTION` event.

## 3. Event bus and priorities

`core/events.py` defines an immutable `Event` (type, payload, priority, source,
correlation id, timestamp, sequence) and an asyncio priority queue.

| Priority | Value | Examples | Policy |
| --- | --- | --- | --- |
| SAFETY | 0 | kill-switch, user speech start, heartbeat lost | never dropped |
| USER_TURN | 1 | transcripts, LLM tokens, TTS chunks, visemes | never dropped |
| DESKTOP_TRIGGER | 2 | window focus, media, close attempt, watchdog beat | never dropped |
| PROACTIVE | 3 | relationship updates, proactive thoughts | never dropped |
| TELEMETRY | 4 | VRAM samples, frames, scene observations | dropped when the queue is full |

Delivery is sequential per event (deterministic ordering), handlers are bounded
by a timeout, failures are counted in `BusStats` and never kill the loop.
`EventBus.wait_for()` provides a timeout-aware await used by tests and startup
handshakes.

## 4. Voice turn and barge-in

```
VAD onset ──► USER_SPEECH_START (p0)
                 │
                 ├─ InterruptController.barge_in()
                 │    ├─ invalidation epoch++
                 │    ├─ cancel TTS frames + LLM token stream
                 │    ├─ record spoken prefix / mid-sentence flag / reaction
                 │    └─ publish ASSISTANT_INTERRUPTED + barge_in_stop actions
                 │
                 └─ avatar blends to attentive posture
```

`InterruptController` is transport-agnostic and synchronous so it is fully
testable. The epoch guard makes late async chunks harmless: any producer holding
a stale `turn_id` is rejected.

## 5. GPU residency and pacing

`core/vram.VRAMScheduler` models three states — RESIDENT, SLEEPING (DDR5 copy),
OFFLOADED (reload from NVMe) — with pinned models, priorities and a DDR5 pool.
The only mutation path for bursts is an async context manager:

```python
async with scheduler.burst("vision_vlm") as lease:
    observation = await vlm.analyse(frame)
# displaced models are restored if they still fit
```

Tier-1 steady state: avatar 1150 + LLM 4400 + STT 450 + TTS 650 = **6650 MB**
of a 7350 MB ceiling. A 1300 MB VLM burst evicts TTS to DDR5, fits at 7300 MB,
and restores it on exit. Pinned/non-offloadable models are never evicted; if a
burst cannot fit, `VRAMExhausted` is raised so the caller can skip the scan.

`core.pacing.FramePacingGovernor` decides the frame cap from GPU load, frame
time, VRAM pressure, fullscreen games and VLM bursts. Downshifts are immediate;
upshifts require a quiet window longer than the cooldown. A fixed 30/60/120
choice from the right-click menu overrides adaptation.

## 6. Brain pipeline

1. `MasterPromptBuilder` assembles persona, relationship snapshot, language
   policy, capability boundaries, live context, memory and output contract.
   Screen text is fenced as untrusted data.
2. `LLMRequest` carries a GBNF grammar generated from `REPLY_ENVELOPE_SCHEMA`,
   so the sampler can only emit the envelope shape.
3. Tokens stream through `InterruptController.push_token` and publish
   `ASSISTANT_TOKEN`; a barge-in stops the loop at the next chunk.
4. `parse_reply` extracts the first JSON object, validates it, normalizes common
   model mistakes, and falls back to plain prose if decoding fails.
5. The reply updates memory (episodes + optional facts), relationship state and
   the avatar expression; TTS streams visemes to the overlay.

### Memory schema (SQLite, `vespera_state.db`)

| Table | Contents |
| --- | --- |
| `episodes` | turns and observations with timestamp, role, importance, session, summary link |
| `facts` | subject/predicate/object with confidence and source episode |
| `summaries` | rolling narrative summaries covering episode ranges |
| `vectors` | float32 embeddings keyed by owner kind + id |
| `meta` | relationship JSON, intimacy tier, schema version, install info |

Retrieval is brute-force cosine over an in-memory vector map; the corpus is one
person's history, so this beats any external vector service in latency and keeps
the local-only guarantee. `HashedEmbedder` is the dependency-free default;
the multilingual MiniLM ONNX embedder plugs into the same protocol.

## 7. IPC contracts

### Core ↔ overlay (WebSocket, loopback only, protocol v1)

Messages are `{"v": 1, "type": "<namespace>.<name>", ...}` and capped at 64 KiB.

Core → host: `overlay.configure`, `overlay.menu`, `overlay.quit`,
`avatar.frame`, `avatar.viseme`, `avatar.hitmask`.

Host → core: `host.hello`, `menu.open`, `menu.select`.

`menu.select` may carry a `value` for sliders and choices; the core applies it
through `MenuController`, persists the override and re-sends `overlay.menu`.
`OverlayServer.send()` broadcasts to every connected peer and returns the
accepted count; the legacy `channel.sent` list is diagnostic history, not the
delivery path.

### Core ↔ phone (HTTP + bearer token, LAN only)

`vespera-core --mobile` starts `core.mobile.MobileServer`: a stdlib threading
HTTP server that serves a mobile web app and `/api/pair|status|chat|menu`. The
six-digit code printed on the PC is exchanged once for a bearer token; every API
call must carry `X-Vespera-Token`, failures are throttled per address, and the
server sends no CORS headers, so a random website cannot drive the LAN endpoint
from the phone's browser. Requests are marshalled onto the core's event loop by
`MobileBridge`, keeping SQLite and persona state single-threaded. The status
payload is curated and never includes filesystem paths.

### Core ↔ watchdog (named pipe, 500 ms)

`\\.\pipe\VesperaCoreHeartbeat`, one JSON line per beat with sequence number.
Three missed beats trigger one `WATCHDOG_HEARTBEAT_LOST` event and a backoff
restart; the monitor re-arms on the next beat without flapping.

Field-level contracts, version negotiation and the watchdog pipe framing live in
[docs/PROTOCOL.md](docs/PROTOCOL.md); the phone guide, including iOS installation,
is [docs/POCKET.md](docs/POCKET.md).

### Shared memory

A length-prefixed (`<II` = length, sequence) JSON frame in a named mapping is
provided for high-rate viseme streams where sockets add jitter. Torn frames are
skipped by sequence check, which is correct for animation data.

## 8. Desktop control and safety

Actions are declared in `vision_desktop.actions` and exported to
`config/desktop_actions.json` / `DESKTOP_ACTIONS_CATALOG.md`. gating order:

```
kill-switch → user speaking → destructive confirmation → capability flag
            → control level → per-action cooldown → allow
```

`core.router.ActionRouter` is the single executor for this order: proactive
intents, antics and menu-driven actions all resolve to action ids, and no
subsystem bypasses the gate. Denials and throttles are outcomes, not exceptions,
so a refused action cannot take the orchestrator down. The antics engine escalates
only through defined stages, with per-stage cooldowns and popup caps, and
`stand_down()` clears everything immediately.

## 9. Failure handling

| Failure | Response |
| --- | --- |
| LLM backend missing/crashes | fallback mock reply, status `degraded`, no crash |
| VLM timeout / VRAM refused | skip scan, keep 60 FPS cap policy intact |
| TTS model absent | silent reply, subtitles/log still produced |
| Bus handler exception | counted, logged, dispatch continues |
| Overlay disconnect | host retries every 2 s; core keeps state |
| Core crash | watchdog restarts with exponential backoff |
| Disk below 25 GB | installer/preflight refuses; runtime guardrail warns |

## 10. Testing strategy

* Pure-logic modules are standard-library only and unit tested (bus, scheduler,
  pacing, relationship, proactive, grammar, prompt, memory, expressions,
  wardrobe, hit-testing, protocol).
* Windows adapters expose the same protocols and are replaced by in-memory /
  mock implementations in tests.
* Full-turn integration tests use `MockLLMBackend` + in-memory SQLite.
* `tests/test_router.py` covers risk gating, kill-switch, destructive
  confirmation and cooldowns; `tests/test_menu.py` covers every menu id against a
  temporary settings file; `tests/test_runtime_integration.py` drives a real
  `VesperaCore` with an in-memory overlay server.
* Documentation is generated and guarded: `tools/render_docs_assets.py` draws the
  README figures from `config/hardware_profiles.json` (so the VRAM picture cannot
  disagree with the scheduler), and `tests/test_docs_assets.py` fails on figure
  drift, malformed SVG, text leaving its frame or a dead Markdown link.
* CI runs ruff and pytest on Ubuntu and Windows; the release workflow additionally
  exports the Godot overlay, freezes binaries, builds the Inno Setup installer and
  publishes SHA-256 checksums.
