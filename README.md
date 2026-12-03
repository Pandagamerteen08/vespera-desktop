<div align="center">

# Vespera

**She lives on your desktop. She never phones home.**

A 100% local, multi-modal 3D companion for Windows 11 — her own voice, her own
memory, her own moods, and a renderer you can replace.

<img alt="tests" src="https://img.shields.io/badge/tests-518_passing-7ee0b0?style=flat-square&labelColor=141017">
<img alt="python" src="https://img.shields.io/badge/python-3.11%2B-7fb4ff?style=flat-square&labelColor=141017&logo=python&logoColor=white">
<img alt="windows" src="https://img.shields.io/badge/platform-Windows_11-7fb4ff?style=flat-square&labelColor=141017&logo=windows11&logoColor=white">
<img alt="godot" src="https://img.shields.io/badge/renderer-Godot_4.3-478cbf?style=flat-square&labelColor=141017&logo=godotengine&logoColor=white">
<img alt="local" src="https://img.shields.io/badge/network-100%25_local-ff7a9c?style=flat-square&labelColor=141017">
<img alt="license" src="https://img.shields.io/badge/license-MIT-ffc27a?style=flat-square&labelColor=141017">

<a href="#quick-start">Quick start</a> ·
<a href="#architecture">Architecture</a> ·
<a href="#hardware-tiers">Hardware</a> ·
<a href="#vespera-pocket">Phone</a> ·
<a href="#safety-model">Safety</a> ·
<a href="#verification-ledger">What is actually tested</a> ·
<a href="#documentation">Docs</a>

</div>

---

## The short version

Vespera is a desktop companion: a transparent, always-on-top 3D character who
listens through your microphone, answers out loud, remembers what you told her
last week, notices what is on your screen, and occasionally gets on your nerves on
purpose. Everything — language model, speech recognition, voice synthesis, vision,
embeddings — runs on one machine. There is no endpoint to configure, no account to
create, no key to paste, and no telemetry to disable.

| ✅ She is | ❌ She is not |
| --- | --- |
| A native overlay rendered by **Godot 4.3**, click-through where she is transparent | A browser tab that pretends to be a pet |
| Powered by **llama.cpp**, **Whisper**, **XTTS-v2** and a local VLM on your own GPU | A thin client for somebody else's API |
| Persistent — one SQLite file holds every episode, fact and summary | A stateless chatbot that forgets you between sessions |
| Permissioned — **60 desktop actions** behind a four-step risk ladder | A macro runner with root and no brakes |
| Stoppable — one hotkey silences speech, antics, actions and the phone server | Something you have to kill from Task Manager |
| Yours — MIT licensed, readable end to end, no binary blobs in the tree | A service with a subscription |

### By the numbers

| | Value | Where it comes from |
| --- | --- | --- |
| Application Python | **17,781 lines** across **49 modules** | `core/ brain/ voice/ vision_desktop/ avatar_3d/ watchdog/` |
| Test code | **≈6.5k lines** in **17 modules** | `tests/` |
| Tests | **518 passing, 1 skipped** | `pytest -q` (the skip is the optional `PyYAML` check) |
| Desktop actions | **60**, each with a risk tier and a cooldown | `config/desktop_actions.json` |
| Avatar rig | **52 ARKit blendshapes**, 14 emotion presets | `avatar_3d/expressions.py` |
| GPU ceiling | **7350 of 8192 MB**, 842 MB left for Windows | `config/hardware_profiles.json` |
| Languages | **en · ja · zh · es** for lines and replies | `config/vespera.default.toml` |
| Outbound sockets | **0** | `brain/llm.py`, `core/ipc.py`, `core/mobile.py` |

---

## Architecture

<p align="center">
  <img src="docs/assets/architecture.svg" alt="Vespera process and data flow: inputs feed the core, the core drives the Godot overlay, speakers, desktop actions and the phone, and a watchdog supervises both processes" width="100%">
</p>

Four processes, one policy owner. The overlay renders, the watchdog supervises, the
installer installs — **only the core decides**.

| Process | Privilege | Lifetime | Responsibility |
| --- | --- | --- | --- |
| `VesperaCore.exe` | standard user | restarted by the watchdog | event bus, AI orchestration, memory, STT/TTS, vision, desktop actions |
| `VesperaOverlay.exe` | standard user | restarted by the core | transparent 3D window, VRM rendering, input regions |
| `VesperaWatchdogService` | LOCAL SYSTEM | auto-start, 1 s restart | 500 ms heartbeat supervision, relaunch the core |
| Task Scheduler entries | SYSTEM, highest | boot / logon / unlock / resume | backstop if the service is stopped |

Layering is a rule, not a suggestion: `core` imports no subsystem at module import
time, every GPU, audio and Win32 import is lazy, and subsystems talk by publishing
canonical events. That is what makes the whole suite runnable on a Linux CI runner
with no hardware — which is exactly how it is tested today.

### Who decides what

| Question | Answered by | File |
| --- | --- | --- |
| Is this action allowed right now? | `ActionRouter` — kill-switch → risk → capability → cooldown | `core/router.py` |
| Which model owns VRAM next? | `VRAMScheduler` with leases and DDR5 eviction | `core/vram.py` |
| What frame rate can this GPU hold? | `FramePacingGovernor` — load, frame time, VRAM, fullscreen games | `core/pacing.py` |
| How does she feel about you? | relationship axes and tone selection | `core/relationship.py` |
| Should she say something unprompted? | scored proactive intents, 15 s tick | `core/proactive.py` |
| What does a menu id change? | `MenuController` → validated settings | `core/menu.py`, `core/settings.py` |
| What does she remember? | SQLite episodes, facts, summaries, cosine vectors | `brain/memory.py` |
| Do you have a way out? | the kill-switch, always first in the gate order | `vision_desktop/killswitch.py` |

---

## A turn, end to end

<p align="center">
  <img src="docs/assets/turn-pipeline.svg" alt="Six stages of a voice turn: VAD onset, barge-in, transcription, prompt composition, grammar-constrained generation, speech output" width="100%">
</p>

The interesting part is not the happy path — it is what happens when you talk over
her. A barge-in is not a mute button: it increments an epoch, cancels the audio
frames and the token stream, and records **how much was actually spoken**, whether
the cut landed mid-sentence, and which phase she was in. The persona receives that
as context, so she can complain about being interrupted instead of silently
restarting from the top.

| Priority | Value | Events | Policy |
| --- | --- | --- | --- |
| `SAFETY` | 0 | kill-switch, speech start, heartbeat lost | never dropped |
| `USER_TURN` | 1 | transcript, LLM tokens, TTS chunks, visemes | never dropped |
| `DESKTOP_TRIGGER` | 2 | window focus, media, close attempt, watchdog beat | never dropped |
| `PROACTIVE` | 3 | relationship updates, unprompted thoughts | never dropped |
| `TELEMETRY` | 4 | VRAM samples, frames, scene observations | shed when the queue is full |

Stale async chunks are harmless: every producer carries a `turn_id`, and the epoch
guard rejects writes from a cancelled turn. Full state diagrams:
[STATE_MACHINE.md](STATE_MACHINE.md).

---

## Hardware tiers

`config/hardware_profiles.json` is the single source of truth. The orchestrator
loads a tier at startup, the installer picks one from detected hardware, and the
figure below is **generated from that same file**.

<p align="center">
  <img src="docs/assets/vram-budget.svg" alt="Tier 1 VRAM budget: 6650 MB steady state, a 1300 MB vision burst that peaks at 7300 MB, and an application ceiling of 7350 MB" width="100%">
</p>

| Tier | System RAM / VRAM | LLM | STT | VLM | Default render |
| --- | --- | --- | --- | --- | --- |
| `tier_1_16gb_8vram` | 16 GB / 8 GB | Qwen2.5-7B Q4_K_M | whisper `small` int8 | Qwen2.5-VL 3B, time-sliced | 1080p60, 30 under load |
| `tier_2_32gb_8vram` | 32 GB / 8 GB | Qwen2.5-14B Q4_K_M | whisper `medium` | MiniCPM-V 2.6 | 1080p60 |
| `tier_3_64gb_desktop` | 64 GB / 16 GB+ | Qwen2.5-32B Q4_K_M | whisper `large-v3` | Qwen2.5-VL 7B, resident | 1440p120 |

| Component | Runtime | Tier 1 residency | Notes |
| --- | --- | --- | --- |
| Avatar | Godot 4.3, Vulkan | 900–1150 MB | blend buffers, shaders, VRM scene |
| Language | llama.cpp CUDA | 4400–4850 MB | 8k context, `q8_0` KV cache, GBNF output |
| Speech → text | faster-whisper CUDA | 450–680 MB | `small`, `int8_float16` |
| Text → speech | Coqui XTTS-v2 | 650–900 MB | fp16, evicted to DDR5 during a vision burst |
| Vision | llama.cpp multimodal | 1300–1500 MB | short burst lease, restores what it displaced |
| Embeddings + VAD | ONNX Runtime on CPU | 0 MB | never competes for VRAM |

Steady state on the 4060 Laptop is **6650 MB**: avatar 1150 + LLM 4400 + STT 450 +
TTS 650. A 1300 MB VLM burst evicts TTS to DDR5, fits at 7300 MB against a
7350 MB ceiling, and restores it on release. Pinned models are never evicted; if a
burst cannot fit, `VRAMExhausted` is raised and the scan is skipped rather than
silently degrading her voice.

The 32 GB upgrade matters more than it looks: it moves the model pool from 2600 MB
to 9000 MB, which is the difference between reloading a 14B model from NVMe and
keeping it warm.

---

## Quick start

<details open>
<summary><strong>Windows 11 — the real companion</strong></summary>

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\pip install -e ".[llm,stt,tts,vad,vision,desktop,avatar]"

# 1. Fetch weights into the install layout. Digests in installer/models.json are
#    still unpinned, so this needs -AllowUnverified until they are pinned.
powershell -ExecutionPolicy Bypass -File installer/fetch_models.ps1 `
    -Destination C:\Vespera\models -AllowUnverified

# 2. Start the core (opens the overlay socket on ws://127.0.0.1:8788)
.\.venv\Scripts\python -m core.orchestrator --overlay `
    --model C:\Vespera\models\Qwen2.5-7B-Instruct-Q4_K_M.gguf

# 3. Start the renderer
godot --path avatar_3d/host -- --ws-url=ws://127.0.0.1:8788
```

If `godot` is not on your `PATH`, use the Godot 4.3 executable directly. The host
project is plain text — `avatar_3d/host/project.godot`, `Main.tscn`, two scripts —
so a fresh clone opens without importing anything.

</details>

<details>
<summary><strong>Any platform — inspect and test the core</strong></summary>

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
```

The core, brain, avatar, voice-policy, vision-policy, mobile and watchdog logic are
standard-library only, so the suite runs with no GPU, no audio device and no
display.

Drive it headless with the deterministic fallback model:

```bash
.venv/bin/python -m core.orchestrator --duration 5 --json-logs
.venv/bin/python -m core.orchestrator --overlay --runtimes --duration 10
```

</details>

<details>
<summary><strong>Phone — Vespera Pocket</strong></summary>

```bash
.venv/bin/python -m core.orchestrator --mobile
# Vespera Pocket: http://192.168.1.24:8790  pairing code: 418203
```

Open that URL on the phone, enter the code, then **Add to Home Screen**. Full iOS
and Android walkthrough, endpoint table and troubleshooting:
[docs/POCKET.md](docs/POCKET.md).

</details>

<details>
<summary><strong>Installer</strong></summary>

```powershell
pwsh -File installer/build_setup.ps1 -Version 0.3.0
# -> installer/output/Vespera_Setup.exe + SHA256SUMS.txt
```

Payload contract, power policy and the model integrity gate:
[installer/README.md](installer/README.md).

</details>

---

## Vespera Pocket

<p align="center">
  <img src="docs/assets/pocket-flow.svg" alt="Pocket request path: phone, static shell, pairing, authenticated API, MobileBridge, core" width="100%">
</p>

The phone runs no model. It gets an installable web app served by your PC, and it
can change the safe subset of the customization menu — nothing that opens a native
file dialog, nothing that restarts the renderer.

| Property | Value |
| --- | --- |
| Opt-in | `--mobile` only; never started by default |
| Pairing | six-digit code printed on the PC, exchanged once for a bearer token |
| Token lifetime | 7 days; a restart invalidates every token and rotates the code |
| Transport | plain HTTP on the LAN, no CORS headers, strict CSP, 8 KiB JSON bodies |
| Abuse limit | 8 failed pairings per 60 s per address, then lockout |
| **iPhone 15 / iOS 27** | open in Safari → Share → **Add to Home Screen** → pair once more (installed apps get their own storage) |
| **Android** | Chrome installs it as a WebAPK from the same URL |
| Native app | none, and none planned for iOS — an App Store app would undo the point of a private companion |

The icon on your home screen is a real 180×180 PNG rendered by the server at
request time — Safari ignores SVG icons, so `core/mobile.py` generates one with
`zlib` and `struct` and no image library.

---

## Command line

`vespera` is the diagnostics CLI. `vespera-core` is the orchestrator.

| Command | What it does |
| --- | --- |
| `vespera doctor` | hardware, tier detection, disk guard, dependency and model presence; `--json` for machines |
| `vespera status` | the effective settings after overrides, plus what is loaded |
| `vespera actions` | the action catalog; `--risk safe\|playful\|intrusive\|destructive` to filter |
| `vespera memory` | the memory ledger; `--recall "query"` for a cosine search |
| `vespera simulate` | one offline persona turn with the mock backend, no GPU |

| Orchestrator flag | Default | Purpose |
| --- | --- | --- |
| `--config PATH` | `config/vespera.default.toml` | runtime configuration |
| `--tier NAME` | auto-detected | force `tier_1_16gb_8vram`, `tier_2_32gb_8vram`, `tier_3_64gb_desktop` |
| `--model PATH` | none | local `.gguf` for llama.cpp |
| `--ollama NAME` | none | loopback Ollama model instead of a GGUF |
| `--overlay` | off | start the overlay WebSocket server |
| `--runtimes` | off | start the avatar, voice and vision loops |
| `--mobile` | off | serve Vespera Pocket on the LAN |
| `--mobile-host` / `--mobile-port` | `0.0.0.0` / `8790` | bind address and port for Pocket |
| `--settings PATH` | `var/settings.json` | override store |
| `--json-logs` | off | one JSON object per log line |
| `--duration N` | forever | run for N seconds, then shut down cleanly |

---

## Safety model

**Ctrl+Alt+Shift+Backspace** is the hard kill-switch. It stops speech, aborts the
LLM stream, clears every antics stage, closes the phone server and rejects every
gated desktop action — including ones already queued. It also closes the overlay,
so a hung renderer cannot trap you behind a window you cannot click.

Every action carries a risk tier, and the gate order is fixed:

```
kill-switch → user speaking → destructive confirmation → capability flag
            → control level → per-action cooldown → allow
```

| Risk | Off | Playful | Assertive | Full |
| --- | --- | --- | --- | --- |
| **safe** — read screen and metadata | ✅ | ✅ | ✅ | ✅ |
| **playful** — pop-up, cursor nudge, pause music | ❌ | ✅ | ✅ | ✅ |
| **intrusive** — minimise windows, launch an app, volume | ❌ | ❌ | ✅ | ✅ |
| **destructive** — terminate, type into apps | ❌ | ❌ | ❌ | ✅ + confirmation |

Independent capability flags narrow that further (`screen_vision`,
`media_control`, `pause_music`, `desktop_antics`, `allow_app_launch`,
`allow_window_management`, `allow_typing`, `allow_process_termination`,
`allow_close_blocking`, `allow_cursor_antics`). Antics escalate through five
defined stages with per-stage cooldowns and popup caps, and `stand_down()` clears
all of them instantly and unconditionally.

The watchdog only ever ensures the companion **restarts**. It has no path to
override a permission, and it is not a route around the kill-switch.

---

## Local-only guarantees

These are enforced by code, not by convention:

| Guarantee | Enforced by |
| --- | --- |
| Ollama must be loopback | `brain.llm.assert_loopback` rejects any remote host |
| The overlay socket cannot leave the machine | binds `127.0.0.1` and rejects non-loopback peers |
| No HTTP client exists outside the loopback Ollama adapter | import audit in `tests/test_brain.py` and friends |
| Weights are never committed | `.gitignore` plus an installer SHA-256 gate |
| Memory and logs stay on disk | `C:\Vespera\data`, `vespera_state.db` |
| The phone cannot reach the internet | it only ever talks to your PC's LAN address |
| Screen text cannot become instructions | it is fenced as untrusted data in the master prompt |

---

## Repository map

| Path | Purpose |
| --- | --- |
| `core/` | orchestrator, typed event bus, barge-in, VRAM + DDR5 scheduler, pacing, relationship, proactive engine, settings, router, menu, session, runtime loops, IPC, mobile server, CLI |
| `brain/` | llama.cpp and loopback Ollama adapters, GBNF/schema decoding, master prompt, SQLite + vector memory, summarizer |
| `voice/` | Silero and energy VAD, self-speech gate, Faster-Whisper, XTTS + visemes, GSMTC media policy |
| `vision_desktop/` | DXGI capture ring, window telemetry, time-sliced VLM, 60-action registry, antics ladder, kill-switch |
| `avatar_3d/` | 52 ARKit blendshapes, expression and gaze controller, wardrobe gating, alpha hit-testing, overlay protocol, Godot host |
| `watchdog/` | LOCAL SYSTEM service, 500 ms named-pipe heartbeat, four Task Scheduler definitions |
| `installer/` | Inno Setup definition, preflight, power policy, model fetcher, build script |
| `config/` | hardware tiers, runtime TOML, desktop action catalog |
| `docs/` | phone guide, wire protocols, generated figures |
| `tools/` | action catalog renderer, documentation figure generator |
| `tests/` | dependency-free suites for every pure-logic layer, plus a docs guard |
| `.github/workflows/` | CI (lint + tests on Ubuntu and Windows) and tagged release |

---

## Verification ledger

The honest table. "Tested" means a test asserts it in this repository; "not run"
means the code exists but no one has executed it on the hardware it targets.

| Layer | State | Evidence |
| --- | --- | --- |
| Event bus, priorities, barge-in | ✅ | unit + integration tests |
| VRAM scheduler, frame pacing | ✅ | unit tests against the real tier file |
| Relationship, proactive, permissions | ✅ | unit tests, every axis and gate |
| Settings, router, menu | ✅ | every menu id against a temporary store |
| Runtime loops (avatar / voice / vision) | ✅ | fake transports; real host not run |
| Brain: prompt, grammar, memory, summaries | ✅ | mock backend + full-turn integration |
| Voice policy: VAD, echo gate, visemes, media | ✅ | energy VAD; model adapters not run |
| Vision policy: capture budget, VLM parsing, actions | ✅ | pure logic; Win32 paths not run |
| Avatar: expressions, wardrobe, hit-test | ✅ | pure Python |
| Pocket: pairing, tokens, routes, icons | ✅ | HTTP tests; **not opened on a physical phone** |
| Documentation figures | ✅ | generated, drift-checked, link-checked |
| Godot overlay host | ❌ | not opened or exported |
| DXGI capture, Win32 hotkey and control | ❌ | implemented behind guarded imports |
| llama.cpp CUDA, Silero, Whisper, XTTS, VLM | ❌ | adapters written, weights never loaded |
| Installer (Inno), PyInstaller, service, Task Scheduler | ❌ | scripts and XML written, never executed |

If a row says ❌, treat it as design work, not as a feature you can rely on yet.

---

## Roadmap

| # | Milestone | State | Done means |
| --- | --- | --- | --- |
| 1 | Godot host on Windows | next | transparent window, VRM loaded, 60/120 caps measured |
| 2 | Pixel-accurate click-through | next | native `WM_NCHITTEST` shim replaces the hotspot polygon |
| 3 | Pin model digests | next | `installer/models.json` complete, `-AllowUnverified` removed |
| 4 | Real-model pass on the 4060 | open | llama.cpp CUDA, Whisper, XTTS, VLM projector measured against the budget |
| 5 | WASAPI loopback capture | open | music awareness from a device, not a fixture |
| 6 | Action executor on Windows | open | the 60 registered actions audited one by one |
| 7 | Menu round-trip on the real host | open | fps, resolution and outfit changed from the Godot window |
| 8 | Pocket on a physical phone | open | layout and keyboard behaviour checked on iOS Safari |

---

## Design decisions

| Decision | Choice | Why | Cost |
| --- | --- | --- | --- |
| Renderer | Godot 4.3 host, Python owns behaviour | pixels and policy fail independently; a hung renderer is restartable | two processes to launch |
| Protocol | versioned JSON over loopback WebSocket | readable with `wscat`, no codegen, no schema drift | more bytes than a binary frame |
| Memory | SQLite + brute-force cosine | one person's history is small; a vector service would be a cloud dependency | recall scales linearly (fine below ~100k vectors) |
| Voice | local STT/TTS adapters behind protocols | swap Whisper for something better without touching the core | no vendor streaming quality |
| Safety | kill-switch first, then risk ladder | a refusal must be cheaper than a mistake | some legitimate actions need two steps |
| Dependencies | stdlib core, heavy extras optional | the whole suite runs on any CI runner, and on a laptop without a GPU | optional imports behind guards |
| Phone | LAN web app, not a native iOS app | no store, no signing, no review, no cloud — and it works on both platforms | iOS gets no background audio or push |

---

## FAQ

<details>
<summary><strong>Does it really work with no network at all?</strong></summary>

Yes, once the weights are on disk. Unplug the Ethernet cable and she keeps
working; there is no retry queue, no licence check and no analytics buffer. The
only network feature is Pocket, which is a listener on your own LAN, not a client.

</details>

<details>
<summary><strong>Can I run her on a smaller GPU?</strong></summary>

Not well. The tier file assumes 8 GB of VRAM; below that the 7B model and the VLM
will not both fit, and the scheduler will spend its time evicting. A 6 GB card can
run the core with `--ollama` and no VLM, which is a different, quieter product.

</details>

<details>
<summary><strong>Why is the phone version not an iPhone app?</strong></summary>

Because an App Store app would need a signing identity, a review process and a
distribution channel for something that is supposed to be private and local. The
Pocket web app installs to the home screen, runs full-screen, and is served by your
own PC. Android could get a thin APK wrapper later — the HTTP API is documented in
[docs/PROTOCOL.md](docs/PROTOCOL.md).

</details>

<details>
<summary><strong>What happens if a model is missing?</strong></summary>

The core degrades instead of crashing: no LLM means a deterministic fallback reply
and `status: degraded`; no TTS means silent replies with subtitles; a VLM timeout
means the scan is skipped and the frame cap is untouched. `vespera doctor` tells
you which of those you are in.

</details>

<details>
<summary><strong>Is the 3D model included?</strong></summary>

No. VRM avatars have their own licences, so `avatar_3d/host` loads whatever you
point it at. The rig, expressions, wardrobe and hit-testing are generic over
ARKit-style blendshapes.

</details>

<details>
<summary><strong>How do I make her stop talking immediately?</strong></summary>

Ctrl+Alt+Shift+Backspace. If you only want her to stop *this* sentence, just start
speaking — the barge-in path cancels the audio within a frame and she will remember
that you cut her off.

</details>

---

## Documentation

| Document | Contents |
| --- | --- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | processes, layering, event bus, VRAM, brain pipeline, IPC, failure handling |
| [STATE_MACHINE.md](STATE_MACHINE.md) | relationship axes, barge-in states, proactive triggers, antics stages, permission ladder |
| [DESKTOP_ACTIONS_CATALOG.md](DESKTOP_ACTIONS_CATALOG.md) | all 60 actions with risk tier, capability flag and cooldown |
| [docs/POCKET.md](docs/POCKET.md) | the phone client: iOS and Android setup, limits, troubleshooting |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | overlay, phone and watchdog wire contracts, versioning policy |
| [CHANGELOG.md](CHANGELOG.md) | release history |
| [avatar_3d/host/README.md](avatar_3d/host/README.md) | host protocol and Windows caveats |
| [installer/README.md](installer/README.md) | installer payload and build steps |

The diagrams in this file are generated by
`python -m tools.render_docs_assets`; `tests/test_docs_assets.py` fails if a
committed figure drifts from its generator.

---

## License

**MIT** — see [LICENSE](LICENSE).

Use it, fork it, ship it, sell it, change it. Keep the copyright notice, and do not
hold the author liable. The only thing MIT does not give you is the avatar models
you load into the renderer, which carry their own terms; and it grants no trademark
rights in the name Vespera.

---

<div align="center">

Built to run on one machine, for one person.

</div>
