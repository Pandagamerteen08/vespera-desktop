<div align="center">

# Vespera

**She lives on your desktop. She never phones home.**

A 100% local, multi-modal 3D companion for Windows 11 — her own voice, her own
memory, her own moods, and a renderer you can replace.

<img alt="tests" src="https://img.shields.io/badge/tests-872_passing-7ee0b0?style=flat-square&labelColor=141017">
<img alt="python" src="https://img.shields.io/badge/python-3.11%2B-7fb4ff?style=flat-square&labelColor=141017&logo=python&logoColor=white">
<img alt="windows" src="https://img.shields.io/badge/platform-Windows_11-7fb4ff?style=flat-square&labelColor=141017&logo=windows11&logoColor=white">
<img alt="godot" src="https://img.shields.io/badge/renderer-Godot_4.3-478cbf?style=flat-square&labelColor=141017&logo=godotengine&logoColor=white">
<img alt="local" src="https://img.shields.io/badge/network-100%25_local-ff7a9c?style=flat-square&labelColor=141017">
<img alt="license" src="https://img.shields.io/badge/license-MIT-ffc27a?style=flat-square&labelColor=141017">

<a href="#quick-start">Quick start</a> ·
<a href="#architecture">Architecture</a> ·
<a href="#perception">Perception</a> ·
<a href="#companion-depth">Depth</a> ·
<a href="#voice-activation">Listening</a> ·
<a href="#memory">Memory</a> ·
<a href="#hardware-tiers">Hardware</a> ·
<a href="#safety-model">Safety</a> ·
<a href="#testing">Testing</a> ·
<a href="#documentation">Docs</a>

</div>

---

## The short version

Vespera is a desktop companion: a transparent, always-on-top 3D character who
listens through your microphone, answers out loud, remembers what you told her
last week, notices what is on your screen, reads the tone of what you say to her,
and occasionally gets on your nerves on purpose. Everything — language model,
speech recognition, voice synthesis, vision, embeddings, the affect lexicon — runs
on one machine. No endpoint to configure, no account, no key, no telemetry.

| ✅ She is | ❌ She is not |
| --- | --- |
| A native overlay rendered by **Godot 4.3**, click-through where she is transparent | A browser tab that pretends to be a pet |
| Powered by **llama.cpp**, **Whisper**, **XTTS-v2** and a local VLM on your GPU | A thin client for somebody else's API |
| Persistent — one SQLite file holds every episode, fact, summary and vector | A stateless chatbot that forgets you between sessions |
| **Affect-aware** — the words you use move her mood, not just a mood preset | A scripted avatar with a fixed set of responses |
| **Attention-aware** — deep work silences her; thrashing gets one careful nudge | A notification generator with no notion of your focus |
| Permissioned — **60 desktop actions** behind a four-step risk ladder | A macro runner with root and no brakes |
| Recoverable — every memory write is snapshot-able, digest-checked, restorable | A single corrupt database away from total loss |

### By the numbers

| | Value | Canonical source |
| --- | --- | --- |
| Application Python | **21,428 lines** across **53 modules** in 6 packages | [docs/REFERENCE.md](docs/REFERENCE.md) |
| Test code | **≈9.7k lines** in **27 modules** | `tests/` |
| Tests | **872 passing, 1 skipped** | `pytest` — the skip is the optional `PyYAML` check |
| Desktop actions | **60**, each with a risk tier and a cooldown | `config/desktop_actions.json` |
| Avatar rig | **52 ARKit blendshapes**, 14 emotion presets | `avatar_3d/expressions.py` |
| Affect lexicon | **145 weighted terms** in 4 languages | `brain/affect.py` |
| GPU ceiling | **7350 of 8192 MB**, 842 MB left for Windows | `config/hardware_profiles.json` |
| Outbound sockets | **0** | `brain/llm.py`, `core/ipc.py`, `core/mobile.py` |

---

## Architecture

<p align="center">
  <img src="docs/assets/architecture.svg" alt="Vespera process and data flow: inputs feed the core, the core drives the Godot overlay, speakers, desktop actions and the phone, and a watchdog supervises both processes" width="100%">
</p>

Four processes, one policy owner. The overlay renders, the watchdog supervises, the
installer installs — **only the core decides**. A hung renderer is restartable, a
crashed core is restarted, and neither can grant itself a permission.

| Process | Privilege | Responsibility |
| --- | --- | --- |
| `VesperaCore.exe` | standard user | bus, AI orchestration, memory, STT/TTS, vision, actions, phone server |
| `VesperaOverlay.exe` | standard user | transparent 3D window, VRM rendering, input regions |
| `VesperaWatchdogService` | LOCAL SYSTEM | 500 ms heartbeat, relaunch the core with backoff |
| Task Scheduler | SYSTEM, highest | startup / logon / unlock / resume backstops |

Layering is a rule, not a suggestion: `core` imports no subsystem at module import
time, every GPU, audio and Win32 import is lazy, and subsystems talk by publishing
canonical events. That is why the whole suite runs on a Linux CI runner with no
hardware — which is exactly how it is tested today. Process detail and the
failure matrix live in [ARCHITECTURE.md](ARCHITECTURE.md).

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
guard rejects writes from a cancelled turn.

---

## Perception

Three small readers sit between the microphone and the personality. None of them
decides anything alone — they annotate a turn or adjust a gate that already exists.

### 1. Affect — what you actually said

`brain/affect.py` scores an utterance against a 145-term lexicon (English,
Japanese, Chinese, Spanish) with negation windows, intensifiers and punctuation
arousal, then maps the winner onto a real relationship interaction. This is the
difference between "she likes me because I clicked the right menu item" and
"she likes me because I said something kind".

| Detected | Maps to | Effect on the relationship |
| --- | --- | --- |
| `compliment` | `Interaction.COMPLIMENT` | affection ↑, trust ↑, irritation ↓ |
| `tease_back` | `Interaction.TEASE_BACK` | affection ↑, possessiveness ↑ |
| `apology` | `Interaction.APOLOGY` | irritation ↓↓, trust ↑ |
| `insult` | `Interaction.INSULT` | affection ↓, trust ↓, irritation ↑ |
| `quality_conversation` | `Interaction.QUALITY_CONVERSATION` | trust ↑ on long or thoughtful turns |
| `neutral` | — | nothing is applied; silence costs nothing |

It is deliberately **not** a neural model: it is a scorer whose decisions you can
read back. `vespera` status reports the last `interaction`, `valence`, `arousal`,
`confidence` and the exact `hits` that fired, so a wrong read is diagnosable
instead of mysterious.

> Known limits, stated rather than hidden: sarcasm is unsolved, quoted insults are
> scored as insults, and one hard insult outweighs several compliments in the same
> sentence. Negation works within a three-token window (`not cute`, `好きじゃない`,
> `不好`, `no eres`), which is where almost all real negation lives.

### 2. Wake word — whether she was addressed

`voice/wakeword.py` is the difference between a companion and a room transcript.
It normalises, then fuzzy-matches a phrase **only at the start of an utterance**
using a real Damerau-Levenshtein distance, and slices the command out of the
untouched text so accents and kanji survive.

| Transcript | Result |
| --- | --- |
| `Vespera, what time is it?` | triggered, distance 0, command `what time is it?` |
| `hey vesper a dim the lights` | triggered, distance 0 (merged token), command `dim the lights` |
| `Vesperra?` | triggered, distance 1, command empty — she was called |
| `I told Vespera about it` | **not** triggered — the phrase is not at the start |

The gate never refuses a turn on its own: `require_phrase=False` turns it into
pass-through, and the orchestrator only uses it to strip the address. Speaker
verification is not implemented and is not pretended.

### 3. Focus — what you are doing

`vision_desktop/focus.py` turns the window telemetry she already receives into
sessions, a fragmentation score and an interruption budget. This is what stops a
companion from becoming a nuisance during the one hour you actually work.

| Situation | Activity | Interruption budget |
| --- | --- | --- |
| 25+ min in one app, settled | `deep_work` | **0 — proactive is skipped entirely** |
| 7 app switches in 10 minutes | `busy` (fragmented) | 1 — a single short nudge at most |
| settled but under the threshold | `busy` | 2 |
| idle desktop, or nothing seen yet | `idle` / `unknown` | 3 |

The trailing window decays, so fragmentation recovers on its own once you settle,
and a title change inside the same app never splits a session.

---

## Companion depth

<p align="center">
  <img src="docs/assets/personality-loop.svg" alt="Four readers feed one persistent state, which produces prompt rules, a proactive gate and the tools you watch her with" width="100%">
</p>

Three things make her feel like someone with a life between turns instead of a turn
machine: she keeps dates, she keeps a diary, and she learns when you work.

### Dates and callbacks

| You say | She stores | What she does with it |
| --- | --- | --- |
| "my birthday is March 3" | a `date:birthday` fact, `03-03` | mentions it on the day and the day before, once |
| "the deadline is 2027-01-15" | a `date:deadline`, with the year | reminds you the morning of |
| "our anniversary is 6/12" | a `date:anniversary` | remembers it every year, leap-aware |
| a passing mention | an episode | can bring it back weeks later, with a weight |

Callbacks are gated by age and importance: nothing from the last week counts, and a
weak mention never reaches the prompt. `vespera timeline` shows what is coming and
which callback she would actually use right now.

### The journal

Once a day, during maintenance, she writes a short entry in her own voice: how the
day went, where the bond is, the last thing that landed. It is a JSONL file next to
the database — one line per local day, idempotent (a restart cannot duplicate a
day), pruned to 400 entries, readable without her.

```bash
vespera journal            # the last five entries
vespera journal --digest   # a week at a glance
vespera journal --json     # machine-readable
```

### Routines

`brain/habits.py` weights every window sample by exponential decay into a 24×7 grid
and predicts what you are doing this hour. Two uses: the proactive score stops
guessing, and `is_unusual()` can notice that you are in the editor at 3 AM.

| Property | Value |
| --- | --- |
| Half-life | 14 days, configurable |
| Kernel | ±1 hour at quarter weight |
| Minimum evidence | 8 observations before it predicts anything |
| Confidence | sample count × separation between the top two activities |
| Forgetting | old routines fade by themselves; nothing is ever reset |

---

## Memory

<p align="center">
  <img src="docs/assets/data-model.svg" alt="One SQLite database with episodes, facts, summaries, vectors and meta, plus a digest-checked backup directory and restore path" width="100%">
</p>

The whole relationship is one SQLite file. That is a strength (no service, no
network, trivial to inspect) and a single point of failure, which is why snapshot
and restore are part of the product instead of an afterthought.

| Table | Holds | Written by |
| --- | --- | --- |
| `episodes` | every turn and observation, with role, importance, session, summary link | each reply |
| `facts` | subject · predicate · object with confidence and source episode | extracted claims |
| `summaries` | rolling narrative covers for ranges of episodes | nightly maintenance |
| `vectors` | float32 embeddings keyed by owner kind + id | every stored row |
| `meta` | relationship axes, intimacy tier, schema version, install info | every relationship change |

Retrieval is brute-force cosine over an in-memory vector map. One person's history
is small; a vector service would be a cloud dependency for a problem that does not
exist yet.

**Backup and restore** (`core/backup.py`, `vespera backup`):

| Guarantee | Implementation |
| --- | --- |
| Consistent snapshot | `VACUUM INTO` on a read-only connection, never a copied `-wal` |
| Integrity | SHA-256 sidecar per file, re-read from disk on every listing |
| Rotation | newest 7 kept, the rest pruned automatically |
| Throttle | one snapshot per 15 minutes unless `--force` |
| Safe restore | digest verified first, then temp file + `os.replace` + stale WAL removal |
| Refusal | a corrupt or renamed backup cannot overwrite the live database |

```bash
vespera backup create --reason before-upgrade
vespera backup list
vespera backup verify
vespera backup restore vespera-memory-20261203-221320-manual.db
```

---

## Voice activation

<p align="center">
  <img src="docs/assets/activation-flow.svg" alt="The listening window as a state machine: idle, armed, listening, command and timeout" width="100%">
</p>

The wake word does not just strip a phrase from a transcript — it opens a window.
`voice/activation.py` owns that window with an injected clock, so she cannot get
stuck listening forever and a television in the next room cannot keep her awake.

| From | Event | To | Why it matters |
| --- | --- | --- | --- |
| idle | a voice starts | armed | she is paying attention, not transcribing |
| armed | speech continues, or a transcript arrives | listening | the phrase was the start of the command |
| listening | speech ends, or a transcript arrives | command | one turn, then straight back to idle |
| armed | window expires (6 s) | timeout | she stops listening |
| listening | silence after a partial utterance (1.2 s) | timeout | half a sentence is not a command |
| listening | the 20 s cap | command or timeout | a stuck microphone cannot hold the turn |

`COMMAND` and `TIMEOUT` are update-only states: by the time you read `flow.state`
the flow is already `IDLE`, so a second transcript can never feed a finished
window. Nothing here needs a wake-word model on the GPU — it is the same text gate
from `brain`, with a clock.

---

## The dashboard

`vespera-core --dashboard` serves a read-only panel on `http://127.0.0.1:8791`.
This is the operator view, not the phone: no pairing, no LAN, no writes, no menu.

| Route | Returns |
| --- | --- |
| `/` | the page: state, relationship axes, focus, VRAM, memory, turns, journal digest |
| `/api/status` | the same `status()` payload the CLI prints, capped at 64 KiB |
| `/api/journal` | the seven-day digest as text |
| anything else | 404, and 405 for a non-GET |

The entire auth model is the bind address plus a per-request loopback check — which
is exactly why the server refuses to start on a non-loopback host, and why the page
loads not one byte from another origin (CSP `default-src 'none'`, no CDN, no fonts,
no images, every value written with `textContent`).

---

## Hardware tiers

<p align="center">
  <img src="docs/assets/vram-budget.svg" alt="Tier 1 VRAM budget: 6650 MB steady state, a 1300 MB vision burst peaking at 7300 MB, and an application ceiling of 7350 MB" width="100%">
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
| Vision | llama.cpp multimodal | 1300–1500 MB | short lease, restores what it displaced |
| Embeddings + VAD | ONNX Runtime on CPU | 0 MB | never competes for VRAM |

Steady state on the 4060 Laptop is **6650 MB**: avatar 1150 + LLM 4400 + STT 450 +
TTS 650. A 1300 MB VLM burst evicts TTS to DDR5, fits at 7300 MB, and restores it
on release. Pinned models are never evicted; if a burst cannot fit, `VRAMExhausted`
is raised and the scan is skipped rather than silently degrading her voice.

---

## Performance budgets

Every number below is enforced by `core/pacing.py` and `core/vram.py`, not hoped for.

| Budget | 30 FPS | 60 FPS | 120 FPS |
| --- | --- | --- | --- |
| Frame budget | 33.3 ms | 16.7 ms | 8.3 ms |
| Avatar+render target | 720p–1440p | 1080p | 1080p–1440p |
| LLM token streaming | unaffected | unaffected | unaffected |
| Downshift trigger | — | GPU load or VRAM pressure | frame time > budget for a quiet window |

| Class | What it covers | Design choice |
| --- | --- | --- |
| Interactive | VAD, barge-in, frame pacing | no allocation on the audio path, priority 0/1 events |
| Streaming | LLM tokens, TTS chunks, visemes | cancellable epochs, bounded channels |
| Batch | VLM scans, summarisation, backup | time-sliced leases, nightly, never on the turn path |

Upshifts require a quiet window longer than the cooldown; downshifts are immediate.
A fixed 30/60/120 choice from the menu overrides adaptation entirely.

---

## Safety model

**Ctrl+Alt+Shift+Backspace** is the hard kill-switch. It stops speech, aborts the
LLM stream, clears every antics stage, closes the phone server and rejects every
gated desktop action — including ones already queued. It also closes the overlay,
so a hung renderer cannot trap you behind a window you cannot click.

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

Antics escalate through five defined stages with per-stage cooldowns and popup
caps; `stand_down()` clears all of them instantly and unconditionally. The watchdog
only ever ensures the companion **restarts** — it has no path to override a
permission.

---

## Your own actions

Drop a `user_actions.json` into the data directory and your actions appear in the
catalog, behind the same gate as the built-ins.

```json
{"version": 1, "actions": [
  {"id": "open-notes", "label": "Open my notes", "command": ["notepad.exe"],
   "category": "app", "risk": "safe", "confirm": false}
]}
```

| Rule | Why |
| --- | --- |
| ids are namespaced `user.` | a file cannot shadow a built-in |
| unknown keys are rejected | a typo is an error, not a silent default |
| arguments with shell metacharacters are rejected | a future executor cannot be injected |
| `destructive` needs `allow_destructive` **and** `confirm` | the ladder applies to your file too |
| at most 32, validated before anything registers | no half-registered catalog |

See [config/user_actions.example.json](config/user_actions.example.json). Declaring
an action is finished work; executing it on Windows is one of the ❌ rows in the
ledger below, because no executor has been run yet.

---

## Security and privacy

The threat model is "someone else is on my Wi-Fi" and "a program I run is
hostile", not "nation state". Here is what actually holds.

| Threat | What stops it |
| --- | --- |
| A website reading a Pocket reply | no CORS headers are ever sent, and the token lives in the client, not a cookie |
| A stranger pairing with your phone bridge | six-digit code printed on the PC, constant-time compare, 8 failures/min/address lockout |
| Port-forwarding the phone by accident | the docs say LAN only, and the server refuses JSON it did not ask for |
| A malicious window title steering the model | screen text is fenced as untrusted data in the master prompt |
| A remote LLM endpoint sneaking in | `brain.llm.assert_loopback` rejects any non-loopback host |
| A corrupted or truncated memory file | digest-checked backups, atomic restore |
| A hung renderer eating clicks | the kill-switch closes the overlay, not just the speech |

What is stored, and where: memory and settings in `C:\Vespera\data`
(`vespera_state.db`, `settings.json`, `backups/`), logs in `var/vespera.log`.
Nothing leaves the machine. `vespera backup` is the export story; there is no
sync, no account and no analytics buffer to clear.

---

## Compatibility

| Platform | State | Notes |
| --- | --- | --- |
| Windows 11 | target | DXGI capture, Win32 hotkey, GSMTC media, installer |
| Windows 10 | likely | untested; the same APIs, older DWM behaviour |
| Linux / macOS | **core only** | the whole test suite runs; no overlay, no capture, no actions |
| Python | 3.11, 3.12 | stdlib-only core; extras pinned in `pyproject.toml` |
| Godot | 4.3 | host project is plain text, opens without importing |
| iPhone (iOS 17–27) | Pocket | Safari → Add to Home Screen; PNG icons; keyboard-safe composer |
| Android | Pocket | Chrome installs it as a WebAPK from the same URL |
| GPU | 8 GB VRAM minimum | CUDA for llama.cpp; CPU fallback is a different, slower product |

---

## Quick start

<details open>
<summary><strong>Windows 11 — the real companion</strong></summary>

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\pip install -e ".[llm,stt,tts,vad,vision,desktop,avatar]"

# 1. Weights. Digests in installer/models.json are still unpinned, so this needs
#    -AllowUnverified until they are pinned.
powershell -ExecutionPolicy Bypass -File installer/fetch_models.ps1 `
    -Destination C:\Vespera\models -AllowUnverified

# 2. Core (overlay socket on ws://127.0.0.1:8788)
.\.venv\Scripts\python -m core.orchestrator --overlay `
    --model C:\Vespera\models\Qwen2.5-7B-Instruct-Q4_K_M.gguf

# 3. Renderer
godot --path avatar_3d/host -- --ws-url=ws://127.0.0.1:8788
```

</details>

<details>
<summary><strong>Any platform — inspect and test the core</strong></summary>

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
```

The core, brain, voice-policy, vision-policy, mobile, backup and watchdog logic are
standard-library only, so the suite runs with no GPU, no audio device and no
display.

</details>

<details>
<summary><strong>Phone — Vespera Pocket</strong></summary>

```bash
.venv/bin/python -m core.orchestrator --mobile
# Vespera Pocket: http://192.168.1.24:8790  pairing code: 418203
```

Open that URL on the phone, enter the code, then **Add to Home Screen**. iOS and
Android walkthrough, endpoint table and troubleshooting:
[docs/POCKET.md](docs/POCKET.md).

</details>

<details>
<summary><strong>Installer</strong></summary>

```powershell
pwsh -File installer/build_setup.ps1 -Version 0.4.0
# -> installer/output/Vespera_Setup.exe + SHA256SUMS.txt
```

</details>

---

## Command line

`vespera` is the diagnostics CLI; `vespera-core` is the orchestrator.

| Command | What it does |
| --- | --- |
| `vespera doctor` | hardware, tier detection, disk guard, dependencies, model presence (`--json`) |
| `vespera status` | effective settings, live relationship, last affect read and focus snapshot |
| `vespera actions` | the action catalog, filterable by `--risk safe\|playful\|intrusive\|destructive` |
| `vespera memory` | the memory ledger; `--recall "query"` for a cosine search |
| `vespera journal` | her private journal: entries, `--digest`, `--json` |
| `vespera timeline` | upcoming dates and the callback she would use |
| `vespera backup` | `create` · `list` · `verify` · `restore` the memory database |
| `vespera simulate` | one offline persona turn with the mock backend, no GPU |
| `vespera-core` | the orchestrator: `--overlay --runtimes --mobile --dashboard --duration N` |

Full flag list and module catalogue: [docs/REFERENCE.md](docs/REFERENCE.md).

---

## Extending it

| Want to | Do this | Where |
| --- | --- | --- |
| Add a desktop action | declare it in the registry with a risk tier and capability flag | `vision_desktop/actions.py`, then re-run `tools/render_action_catalog.py` |
| Teach another language | add lexicon weights, then extend the antics pools | `brain/affect.py`, `vision_desktop/antics.py` |
| Swap the model backend | implement the `LLMBackend` protocol (streaming + `name`) | `brain/llm.py` |
| Add a menu item | map an id to a validated setting and a live object | `core/menu.py`, `core/settings.py` |
| Change the rig | point the host at another VRM; blendshapes are generic | `avatar_3d/host/Main.tscn` |
| Add a phone control | allowlist the menu id and expose it in the app | `core/mobile.py` (`MOBILE_MENU_ITEMS`) |
| Add a proactive trigger | add a candidate with a base weight and cooldown | `core/proactive.py` |

The rule that keeps this cheap: policy lives in `core`, capability lives in the
subsystem, and nothing talks to the GPU at import time.

---

## Testing

```bash
.venv/bin/python -m pytest -q            # 872 tests, 1 skipped, no hardware
.venv/bin/python -m ruff check .         # lint and import order
.venv/bin/python -m tools.render_docs_assets --check   # figures and reference drift
```

| Layer | Covered by | What it proves |
| --- | --- | --- |
| Bus, priorities, barge-in | `tests/test_core.py` | ordering, epochs, cancellation, no dropped safety events |
| VRAM and pacing | `tests/test_core.py` | budgets against the real tier file, downshift/upshift hysteresis |
| Relationship and affect | `tests/test_core.py`, `tests/test_affect.py` | every axis, every interaction, negation and intensifiers |
| Wake word | `tests/test_wakeword.py` | fuzzy match, position, stripping, 10k-char input |
| Focus | `tests/test_focus.py` | sessions, fragmentation decay, interruption budget |
| Memory and backup | `tests/test_brain.py`, `tests/test_backup.py` | recall, summaries, snapshot/restore, digest refusal |
| Dates and callbacks | `tests/test_timeline.py` | storage round-trip, year wrap, leap day, callback gating |
| Journal | `tests/test_journal.py` | one entry per day, corrupt line tolerance, prune, digest |
| Routines | `tests/test_habits.py` | decay, kernel, confidence, activity cap, state round-trip |
| Listening window | `tests/test_activation.py` | every transition, expiry, stuck microphone |
| Dashboard | `tests/test_dashboard.py` | routes, headers, loopback refusal, payload cap |
| User actions | `tests/test_user_actions.py` | schema, injection rejection, destructive gate, atomic registration |
| Settings, router, menu | `tests/test_settings.py`, `tests/test_router.py`, `tests/test_menu.py` | every id, every gate, every cooldown |
| Phone | `tests/test_mobile.py` | pairing, tokens, routes, icons, body caps |
| Orchestration | `tests/test_runtime_integration.py` | a real core: menu → settings → pacing, affect → axes, focus → silence |
| Docs | `tests/test_docs_assets.py` | figure drift, SVG validity, dead links, stale reference |

### Verification ledger

The honest table. "Tested" means a test asserts it here; "not run" means the code
exists but nobody has executed it on the hardware it targets.

| Layer | State | Evidence |
| --- | --- | --- |
| Event bus, priorities, barge-in | ✅ | unit + integration tests |
| VRAM scheduler, frame pacing | ✅ | unit tests against the real tier file |
| Relationship, affect, proactive, permissions | ✅ | unit + integration tests |
| Settings, router, menu | ✅ | every menu id against a temporary store |
| Wake word, focus, backup | ✅ | unit tests with fake clocks |
| Dates, journal, routines, listening window | ✅ | unit + integration tests with fake clocks |
| Dashboard, user-action loader | ✅ | HTTP tests, schema tests; page never opened in a browser |
| Runtime loops (avatar / voice / vision) | ✅ | fake transports; real host not run |
| Brain: prompt, grammar, memory, summaries | ✅ | mock backend + full-turn integration |
| Pocket: pairing, tokens, routes, icons | ✅ | HTTP tests; **not opened on a physical phone** |
| Documentation | ✅ | generated, drift-checked, link-checked |
| Godot overlay host | ❌ | not opened or exported |
| DXGI capture, Win32 hotkey and control | ❌ | implemented behind guarded imports |
| llama.cpp CUDA, Silero, Whisper, XTTS, VLM | ❌ | adapters written, weights never loaded |
| Installer (Inno), PyInstaller, service, Task Scheduler | ❌ | scripts and XML written, never executed |

If a row says ❌, treat it as design work, not a feature you can rely on yet.

---

## Roadmap

| # | Milestone | State | Done means |
| --- | --- | --- | --- |
| 1 | Godot host on Windows | next | transparent window, VRM loaded, 60/120 caps measured |
| 2 | Pixel-accurate click-through | next | native `WM_NCHITTEST` shim replaces the hotspot polygon |
| 3 | Pin model digests | next | `installer/models.json` complete, `-AllowUnverified` removed |
| 4 | Real-model pass on the 4060 | open | llama.cpp CUDA, Whisper, XTTS, VLM measured against the budget |
| 5 | Speaker verification | open | wake word refuses a voice that is not yours |
| 6 | WASAPI loopback capture | open | music awareness from a device, not a fixture |
| 7 | Action executor on Windows | open | the 60 registered actions audited one by one |
| 8 | Pocket on a physical phone | open | layout and keyboard checked on iOS Safari |

---

## Design decisions

| Decision | Choice | Why | Cost |
| --- | --- | --- | --- |
| Renderer | Godot host, Python owns behaviour | pixels and policy fail independently; a hung renderer is restartable | two processes to launch |
| Protocol | versioned JSON over loopback WebSocket | readable with `wscat`, no codegen, no schema drift | more bytes than a binary frame |
| Memory | SQLite + brute-force cosine | one person's history is small; a vector service is a cloud dependency | recall scales linearly (fine below ~100k vectors) |
| Affect | lexicon scorer, not a model | debuggable, deterministic, no extra VRAM, works in four languages | sarcasm is out of reach |
| Attention | focus sessions from window telemetry | the cheapest signal that already exists | no per-app importance ranking |
| Safety | kill-switch first, then risk ladder | a refusal must be cheaper than a mistake | some legitimate actions need two steps |
| Phone | LAN web app, not a native iOS app | no store, no signing, no review — and it works on both platforms | no background audio or push |
| Dependencies | stdlib core, heavy extras optional | the suite runs anywhere, including a laptop without a GPU | optional imports behind guards |

---

## Single source of truth

Nothing in this repository is documented twice. Each fact has one canonical home,
and generated files are regenerated by one command:

| Topic | Canonical file | Generated? |
| --- | --- | --- |
| Module catalogue, line counts, exports | [docs/REFERENCE.md](docs/REFERENCE.md) | ✅ yes |
| Diagrams in this README | `docs/assets/*.svg` | ✅ yes |
| VRAM budgets, tiers, model choices | `config/hardware_profiles.json` | — |
| Processes, layering, failure handling | [ARCHITECTURE.md](ARCHITECTURE.md) | — |
| Relationship, barge-in, antics, permissions | [STATE_MACHINE.md](STATE_MACHINE.md) | — |
| Overlay, phone and watchdog wire contracts | [docs/PROTOCOL.md](docs/PROTOCOL.md) | — |
| Phone install, limits, troubleshooting | [docs/POCKET.md](docs/POCKET.md) | — |
| Desktop action catalogue | [DESKTOP_ACTIONS_CATALOG.md](DESKTOP_ACTIONS_CATALOG.md) | ✅ yes |
| Release history | [CHANGELOG.md](CHANGELOG.md) | — |
| CLI behaviour | `core/cli.py` and this README | — |
| User-action schema | `config/user_actions.example.json` and `core/user_actions.py` | — |

`tests/test_docs_assets.py` enforces the generated ones: a stale figure, a stale
reference, a broken link or a table name that no longer exists fails CI.

---

## FAQ

<details>
<summary><strong>Does it really work with no network at all?</strong></summary>

Yes, once the weights are on disk. Unplug the cable and she keeps working; there
is no retry queue, no licence check and no analytics buffer. The only network
feature is Pocket, which listens on your own LAN rather than dialling out.

</details>

<details>
<summary><strong>Will the affect scorer misread me?</strong></summary>

Sometimes. It is a lexicon, not a model: sarcasm, jokes and quoted insults will
sometimes land wrong. What makes that tolerable is that it is visible — `vespera
status` shows the interaction, the confidence and the exact words that fired, and
`AffectAnalyzer(lexicon=...)` accepts a replacement lexicon without touching
anything else.

</details>

<details>
<summary><strong>Does she stop talking when I start working?</strong></summary>

Yes. Twenty-five minutes in one app with few switches sets her interruption budget
to zero, and the proactive tick returns before it scores anything. The countdown
resets the moment you start switching around, because that is a different moment:
she may risk one short nudge then, not a cascade.

</details>

<details>
<summary><strong>Can I run her on a smaller GPU?</strong></summary>

Not well. The tier file assumes 8 GB of VRAM; below that the 7B model and the VLM
cannot both fit, and the scheduler spends its time evicting. A 6 GB card can run
the core with `--ollama` and no VLM, which is a different, quieter product.

</details>

<details>
<summary><strong>Why is the phone version not an iPhone app?</strong></summary>

An App Store app would need a signing identity, a review process and a distribution
channel for something that is supposed to be private and local. The Pocket web app
installs to the home screen and is served by your own PC. Android could get a thin
APK wrapper later; the API is documented in [docs/PROTOCOL.md](docs/PROTOCOL.md).

</details>

<details>
<summary><strong>What happens if a model is missing?</strong></summary>

She degrades instead of crashing: no LLM means a deterministic fallback reply and
`status: degraded`; no TTS means silent replies with subtitles; a VLM timeout means
the scan is skipped and the frame cap is untouched. `vespera doctor` tells you
which of those you are in.

</details>

<details>
<summary><strong>Is the 3D model included?</strong></summary>

No. VRM avatars have their own licences, so `avatar_3d/host` loads whatever you
point it at. The rig, expressions, wardrobe and hit-testing are generic over
ARKit-style blendshapes.

</details>

<details>
<summary><strong>Where does her journal live, and can she read it back?</strong></summary>

Next to the database: `C:\Vespera\data\journal.jsonl`, one JSON object per day. She
does not quote it back in conversation — it is her record, not a prompt source — but
`vespera journal` prints it, `--digest` summarises a week, and the dashboard shows
the same digest. Deleting the file is safe; she starts a new one the next night.

</details>

<details>
<summary><strong>How do I make her stop talking immediately?</strong></summary>

Ctrl+Alt+Shift+Backspace. If you only want her to stop *this* sentence, just start
speaking — the barge-in path cancels the audio within a frame, and she will
remember that you cut her off.

</details>

---

## Documentation

| Document | Contents |
| --- | --- |
| [docs/REFERENCE.md](docs/REFERENCE.md) | generated module catalogue: every file, its exports and its line count |
| [ARCHITECTURE.md](ARCHITECTURE.md) | processes, layering, event bus, VRAM, brain pipeline, failure handling |
| [STATE_MACHINE.md](STATE_MACHINE.md) | relationship axes, barge-in states, proactive triggers, antics stages, permission ladder |
| [DESKTOP_ACTIONS_CATALOG.md](DESKTOP_ACTIONS_CATALOG.md) | all 60 actions with risk tier, capability flag and cooldown |
| [docs/POCKET.md](docs/POCKET.md) | the phone client: iOS and Android setup, limits, troubleshooting |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | overlay, phone and watchdog wire contracts, versioning policy |
| [CHANGELOG.md](CHANGELOG.md) | release history |
| [avatar_3d/host/README.md](avatar_3d/host/README.md) | host protocol and Windows caveats |
| [installer/README.md](installer/README.md) | installer payload and build steps |

---

## License

**MIT** — see [LICENSE](LICENSE).

Use it, fork it, ship it, sell it, change it. Keep the copyright notice, and do not
hold the author liable. MIT does not cover the avatar models you load into the
renderer (their own terms), and it grants no trademark rights in the name Vespera.

---

<div align="center">

Built to run on one machine, for one person.

</div>
