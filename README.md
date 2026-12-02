# Vespera

A **100% local, multi-modal 3D desktop companion** for Windows 11. Vespera lives on
your desktop as a transparent, always-on-top anime-style avatar with her own voice,
memory, moods and opinions. Every model — language, speech, vision, embeddings —
runs on your machine. There is no cloud endpoint, no account, and no telemetry.

Target machine: RTX 4060 Laptop (8 GB VRAM) · Ryzen 7 7435HS · 16 GB DDR5 · 1440p
external display.

---

## Status

This repository is the full engineering scaffold plus a working, tested Python
core. Windows-only layers are implemented behind guarded imports and were not
executed in this Linux environment; the renderer host has not been built.

| Area | Implementation | Verified in this repo |
| --- | --- | --- |
| Event bus, priorities, barge-in | Complete | ✅ unit + integration tests |
| VRAM scheduler + frame pacing | Complete | ✅ unit tests |
| Relationship / intimacy state machine | Complete | ✅ unit tests |
| Proactive behaviour scoring | Complete | ✅ unit tests |
| Settings store + right-click menu | Complete | ✅ unit + integration tests |
| Runtime loops (avatar / vision / voice) | Complete | ✅ fake-transport tests; real host not run |
| Phone companion (PWA over LAN) | Complete | ✅ HTTP + pairing tests; not opened on a physical phone |
| LLM adapters (llama.cpp, Ollama) | Complete (lazy load) | ⚠️ mock path only; real weights not run |
| GBNF + JSON-schema decoding | Complete | ✅ generated + validated in tests |
| Master system prompt, memory, summaries | Complete | ✅ unit + full-turn tests |
| Avatar expressions, wardrobe, hit-testing | Complete | ✅ unit tests |
| Godot overlay host | Scaffold (`avatar_3d/host`) | ❌ not opened/exported |
| Silero VAD, Faster-Whisper, XTTS, GSMTC | Implemented adapters | ⚠️ energy VAD + policy tested; models not run |
| DXGI capture, Win32 telemetry, VLM, actions | Implemented, 60-action registry | ⚠️ pure logic tested; Win32 paths not run |
| Watchdog service, Task Scheduler, installer | Complete scripts + XML | ⚠️ builders tested; not executed on Windows |
| GitHub Actions CI + release | Complete workflows | ❌ not run |

---

## Architecture at a glance

```
                 ┌──────────────────────────────────────────────┐
  mic ──► VAD ──►│                 VesperaCore                   │
                 │  event bus · interrupts · VRAM · pacing       │
  screen ───────►│  relationship · proactive · memory · prompt   │
                 │                                              │
  media ────────►│  ├─ brain     llama.cpp / Ollama + SQLite    │
                 │  ├─ voice     whisper · XTTS · visemes        │
                 │  ├─ vision    DXGI · VLM · antics · actions   │
                 │  └─ avatar    expressions · wardrobe · IPC    │
                 └───────────────┬──────────────────────────────┘
                                 │ loopback WS / shared memory
                        ┌────────▼────────┐       ┌──────────────────┐
                        │ Godot overlay   │       │ Watchdog service │
                        │ (transparent)   │◄─────►│ + Task Scheduler │
                        └─────────────────┘ 500ms └──────────────────┘
```

Full detail: [ARCHITECTURE.md](ARCHITECTURE.md) · persona and behaviour:
[STATE_MACHINE.md](STATE_MACHINE.md) · desktop actions:
[DESKTOP_ACTIONS_CATALOG.md](DESKTOP_ACTIONS_CATALOG.md).

---

## Repository map

| Path | Purpose |
| --- | --- |
| `core/` | Async orchestrator, typed event bus, barge-in engine, VRAM + DDR5 scheduler, frame pacing, relationship machine, proactive engine, persistent settings, action router, menu controller, session tracking, avatar/voice/vision runtime loops, loopback IPC, config, structured logging |
| `brain/` | LLM adapters, GBNF/schema decoding, master prompt builder, SQLite + vector memory, summarizer |
| `voice/` | Silero/energy VAD, self-speech gate, Faster-Whisper STT, XTTS + viseme streaming, GSMTC media policy |
| `vision_desktop/` | DXGI capture ring, window telemetry, time-sliced VLM, 60-action registry, antics ladder, kill-switch |
| `avatar_3d/` | 52 ARKit blendshapes, expression/gaze controller, wardrobe gating, alpha hit-testing, overlay protocol, Godot host |
| `watchdog/` | LOCAL SYSTEM service, 500 ms named-pipe heartbeat, Task Scheduler XML, install script |
| `installer/` | Inno Setup definition, PowerShell preflight/model fetch/power policy, build script |
| `config/` | Hardware tiers, runtime TOML, desktop action catalog |
| `tests/` | Dependency-free suites for every pure-logic layer |
| `.github/workflows/` | CI (lint + tests) and tagged release (overlay export, installer, checksums) |

---

## Quick start

### Any platform — inspect and test the core

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest -q
```

The core, brain, avatar, voice-policy, vision-policy and watchdog logic are
standard-library only, so the whole suite runs without a GPU or audio device.

Run the orchestrator headless with the deterministic fallback model:

```bash
.venv/bin/python -m core.orchestrator --duration 5 --json-logs

# Read-only diagnostics and the effective settings
.venv/bin/vespera doctor
.venv/bin/vespera status

# Also start the overlay bridge and the avatar frame pump
.venv/bin/python -m core.orchestrator --overlay --runtimes --duration 10
```

Menu selections from the avatar window are applied by `core/menu.py` and written
to `var/settings.json` (override with `--settings PATH`). Only changed keys are
stored; an upgrade to the shipped defaults still reaches you. `vespera-core`
remains the orchestrator entry point.

### Windows 11 — the real companion

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\pip install -e ".[llm,stt,tts,vad,vision,desktop,avatar]"

# 1. Fetch models into the install layout. While installer/models.json digests are
#    still unpinned this needs -AllowUnverified; remove it once they are pinned.
powershell -ExecutionPolicy Bypass -File installer/fetch_models.ps1 -Destination C:\Vespera\models -AllowUnverified

# 2. Run the core (starts the overlay socket on ws://127.0.0.1:8788)
.\.venv\Scripts\python -m core.orchestrator --overlay --model C:\Vespera\models\Qwen2.5-7B-Instruct-Q4_K_M.gguf

# 3. Run the avatar host
godot --path avatar_3d/host -- --ws-url=ws://127.0.0.1:8788
```

### Phone companion (Vespera Pocket)

The core can serve a phone-sized web app on your home LAN. The phone runs no
model: it sends text to the PC and receives replies, so memory and persona stay
in one place.

```bash
.venv/bin/python -m core.orchestrator --mobile
# Vespera Pocket: http://192.168.1.24:8790  pairing code: 123456
```

Open that URL on the phone, enter the code, then use **Add to Home Screen** for
an app-like window. Tokens last seven days; **Unpair** removes one. The phone can
toggle antics, subtitles, screen vision, media control, proactivity and language,
plus fps/resolution/outfit and the kill-switch — nothing that needs a native file
picker.

**LAN only.** Do not port-forward this port. The bridge is token-paired,
CORS-disabled, JSON-only and size-capped, and it requires the desktop process to
be running; the desktop core cannot run on a phone.

### Build the installer

```powershell
pwsh -File installer/build_setup.ps1 -Version 0.2.0
# -> installer/output/Vespera_Setup.exe + SHA256SUMS.txt
```

See [installer/README.md](installer/README.md) for the payload contract and the
model integrity gate.

---

## Hardware tiers

`config/hardware_profiles.json` is the single source of truth; the orchestrator
loads the tier at startup and the installer selects it from detected hardware.

| Tier | RAM / VRAM | LLM | STT | VLM | Default render |
| --- | --- | --- | --- | --- | --- |
| `tier_1_16gb_8vram` | 16 GB / 8 GB | 7–8B Q4_K_M | whisper `small` int8 | 3B, time-sliced | 1080p60 (30 under load) |
| `tier_2_32gb_8vram` | 32 GB / 8 GB | 14B Q4_K_M | whisper `medium` | MiniCPM-V 2.6 | 1080p60 |
| `tier_3_64gb_desktop` | 64 GB / 16 GB+ | 32B Q4_K_M | whisper `large-v3` | 7B resident | 1440p120 |

Tier 1 budget (MB): avatar 900–1150 · LLM 4400–4850 · STT 450–680 ·
TTS 650–900 · VLM 1300 burst · embeddings/VAD on CPU. Application ceiling is
**7350 of 8192 MB**, leaving 842 MB for DWM, the 1440p desktop and driver.

---

## Local-only guarantees

These are enforced by code, not by convention:

* Ollama endpoints must be loopback — `brain.llm.assert_loopback` rejects remote hosts.
* The overlay WebSocket binds `127.0.0.1` and rejects non-loopback peers.
* No HTTP client exists outside the loopback Ollama adapter.
* Model weights are gitignored and fetched by the installer with SHA-256 verification.
* Memory, relationship state and logs live on the local disk (`C:\Vespera\data`).

## Safety

* **Ctrl+Alt+Shift+Backspace** is the hard kill-switch: stops speech, aborts the
  LLM stream, clears antics and rejects every gated desktop action.
* Everything is risk-tiered (`safe → playful → intrusive → destructive`).
  Destructive actions need `control_level = "full"` *and* explicit confirmation.
* Fullscreen games suppress all proactive behaviour except battery warnings.
* Antics stop immediately when the switch is engaged; the watchdog service only
  ensures the companion restarts, never that it overrides permissions.

---

## Known gaps / next milestones

1. **Build and run the Godot host** on Windows, load a VRM, and verify transparent
   window behaviour and 60/120 FPS caps.
2. **Pixel-accurate OS click-through** requires a small native `WM_NCHITTEST` shim;
   the host currently approximates it with a hotspot polygon.
3. **Pin model digests** in `installer/models.json` and remove the installer's
   `-AllowUnverified` switch before a public release.
4. **Real-model integration pass**: llama.cpp CUDA build, Silero ONNX, Whisper,
   XTTS, and the Qwen2.5-VL projector all need end-to-end runs on the 4060.
5. **Native audio capture** (`WASAPI` loopback for music awareness) is specified
   and policy-tested but not wired to a device.
6. **Antics catalog execution**: 60 actions are registered; the executor reports
   Windows-only actions as unimplemented until tested on Windows.
7. **Menu round-trip on the real host**: the controller is covered through an
   in-memory transport; selecting fps, resolution or an outfit from the Godot
   window still needs one manual pass on Windows.

## Documentation

* [ARCHITECTURE.md](ARCHITECTURE.md) — processes, protocols, budgets, failure modes.
* [STATE_MACHINE.md](STATE_MACHINE.md) — relationship, barge-in, proactive and permission state.
* [DESKTOP_ACTIONS_CATALOG.md](DESKTOP_ACTIONS_CATALOG.md) — every desktop action and its risk.
* [CHANGELOG.md](CHANGELOG.md) — release history.
* [avatar_3d/host/README.md](avatar_3d/host/README.md) — host protocol and Windows caveats.
* [installer/README.md](installer/README.md) — installer payload and build steps.

## License

License is not chosen yet (all rights reserved until decided).
