# Changelog

All notable changes to Vespera are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project aims at
semantic versioning once binaries are published.

## [0.5.0] — 2026-12-03

The depth pass: she keeps dates, keeps a diary, learns your routine, opens a
listening window instead of transcribing the room, and hands you two ways to watch
her work — plus your own actions in a JSON file.

### Added

* **Dates and callbacks** (`brain/timeline.py`) — important dates live in the
  existing `facts` table under a `date:<kind>` predicate, so they survive backup and
  restore; `upcoming()` is leap-aware and year-wrapping, `mention_callback()`
  resurfaces an old episode only when it is older than a week, and
  `best_callback()` picks what is worth saying. The orchestrator injects the result
  into the prompt as a rule and reports it in `status()`.
* **Mood journal** (`brain/journal.py`, `vespera journal`) — one entry per local day
  in append-only JSONL, idempotent per day, pruned to 400, with a Markdown digest.
  `run_maintenance()` writes it.
* **Routine learner** (`brain/habits.py`) — decayed 24×7 activity histogram with a
  ±1-hour kernel, a minimum-evidence gate, a confidence that separates the top two
  activities, and `is_unusual()` for the 3 AM surprise.
* **Listening window** (`voice/activation.py`) — idle → armed → listening → command
  with a real expiry, a silence close, a 20 s stuck-microphone cap and a
  too-short rejection; command states are update-only so a finished window cannot
  take a second transcript.
* **Operator dashboard** (`core/dashboard.py`, `--dashboard`) — loopback-only page
  and JSON on `127.0.0.1:8791`, no pairing, no writes, CSP-locked and
  `textContent`-only.
* **User-defined actions** (`core/user_actions.py`, `config/user_actions.example.json`)
  — a strict JSON schema that becomes real `DesktopAction`s behind the same gate:
  namespaced ids, unknown keys rejected, shell metacharacters rejected, destructive
  actions double-gated.
* Two generated figures (`personality-loop.svg`, `activation-flow.svg`).

### Changed

* The orchestrator wires all six: habit observation from window focus, anniversary
  and callback rules into the prompt, journal writing in maintenance, the dashboard
  lifecycle in `start()`/`stop()`, user actions registered at construction, and
  `status()` gained `activation`, `callback`, `timeline`, `habits`, `journal`,
  `actions` and `dashboard`.
* `data_dir` now also decides where the journal and `user_actions.json` live, so a
  portable install or a test can keep everything in one directory.
* Version bumped to `0.5.0`.

## [0.4.0] — 2026-12-03

The perception pass: she now reads what you said to her, whether she was
addressed at all, and how hard you are concentrating — and the memory file grew a
way back from corruption.

### Added

* **Affect** (`brain/affect.py`) — a deterministic, explainable multilingual
  scorer: a 145-term lexicon across English, Japanese, Chinese and Spanish with
  negation windows, intensifier caps and punctuation arousal. It maps an utterance
  onto a real `core.relationship.Interaction`, so kindness and cruelty move the
  relationship ledger instead of every turn landing on the same axes. `vespera
  status` reports the last read, its confidence and the words that fired.
* **Wake word** (`voice/wakeword.py`) — prefix-only fuzzy matching over Damerau-
  Levenshtein distance, tolerant of "vesperra" and "hey vesper a", with the
  command sliced out of the untouched transcript. Never rejects a turn on its own.
* **Focus** (`vision_desktop/focus.py`) — window samples become sessions, a
  trailing-window fragmentation score and an interruption budget. Deep work (25
  minutes settled) sets the budget to zero and the proactive tick returns before
  it scores anything.
* **Backups** (`core/backup.py`, `vespera backup create|list|verify|restore`) —
  `VACUUM INTO` snapshots with SHA-256 sidecars, rotation to seven, a 15-minute
  throttle, and an atomic restore that refuses a corrupt file.
* **Generated reference** (`docs/REFERENCE.md`) — module catalogue built by
  importing the code: packages, exports, line counts and the first line of each
  module docstring.
* **Memory figure** (`docs/assets/data-model.svg`) — the SQLite tables and the
  backup/restore path, drift-checked against `brain/memory.py`.

### Changed

* The orchestrator wires all three readers: wake-phrase stripping before a turn,
  affect applied through the relationship machine, focus feeding
  `ProactiveContext.activity` and suppressing proactive output during deep work.
  `status()` now reports `affect`, `wake_word` and `focus`.
* **Documentation de-duplicated.** Wire contracts live only in `docs/PROTOCOL.md`
  and `ARCHITECTURE.md` links to them; the module catalogue lives only in
  `docs/REFERENCE.md`; the README gained a single-source-of-truth table, a
  perception section, a security model, a compatibility matrix, performance
  budgets, an extension guide and a merged testing/verification section.
* Version bumped to `0.4.0`.

## [0.3.0] — 2026-12-03

Documentation, packaging and phone-client pass. Core behaviour is unchanged
except for Vespera Pocket, which now installs and behaves properly on iOS.

### Added

* **License** — the project is now MIT (`LICENSE`), declared as an SPDX expression
  in `pyproject.toml` together with `license-files`.
* **Generated figures** — `tools/render_docs_assets.py` draws the four README
  diagrams (process flow, turn pipeline, VRAM budget, Pocket request path) from
  repository data; `docs/assets/*.svg` is committed output, and `--check` fails on
  drift. The VRAM chart reads `config/hardware_profiles.json`, so the picture and
  the scheduler cannot disagree.
* **Phone guide** — `docs/POCKET.md`: iOS and Android installation, the menu
  allowlist, the route table, limits and troubleshooting.
* **Protocol reference** — `docs/PROTOCOL.md`: overlay v1 message contracts,
  Pocket HTTP pairing and auth, watchdog heartbeat, shared-memory framing and the
  versioning policy.
* **Docs tests** — `tests/test_docs_assets.py` guards figure drift, SVG
  well-formedness, text leaving its frame, Markdown link resolution and unused
  figures.
* **iOS install support in Pocket** — real 180×180 and 192×192 PNG icons encoded
  in-process with `zlib` and `struct` (Safari ignores SVG icons), an Apple touch
  icon link, `apple-mobile-web-app-*` meta tags, `visualViewport` keyboard
  handling so the composer clears the on-screen keyboard, standalone detection
  with an Add-to-Home-Screen hint, an online/offline banner, a status poll that
  pauses while the app is hidden, and a pairing field that accepts a pasted code.

### Changed

* **README** rewritten around the generated figures: badges, architecture and
  process tables, the turn pipeline with the event priorities, tier and model
  matrices, CLI reference, a risk-ladder matrix, a local-only guarantees table, an
  honest verification ledger, a roadmap and a design-decisions table.
* `pyproject.toml` requires `setuptools>=77` for PEP 639 metadata, and the version
  is `0.3.0` in `core/__init__.py` and the orchestrator status payload.

## [0.2.0] — 2026-12-02

Second engineering pass: the core now owns a persistent settings layer, one
permission-gated action router and the runtime loops that drive the avatar and
screen awareness. Windows execution is still unverified.

### Added

* **Settings** — `core/settings.py` with overrides-only JSON, atomic writes,
  validation before mutation, quarantine of corrupt files, change subscriptions
  and a menu-state projection.
* **Menu** — `core/menu.py` applies every right-click item: fps/adaptive,
  resolution, monitor, scale, always-on-top, click-through, outfit (with tier
  override), blush/aura, persona sliders, language, subtitles, permissions,
  control level, kill-switch, diagnostics readouts and quit.
* **Router** — `core/router.py` resolves dynamic action ids
  (`avatar.expression:*`, `avatar.outfit:*`, `antics.*`, `tts.speak:*`,
  `audio.*`), short-circuits on the kill-switch, applies the risk ladder and
  destructive confirmation, enforces per-action cooldowns and records an audit
  deque.
* **Runtime loops** — `core/avatar_runtime.py` (frame/viseme pump),
  `core/voice_runtime.py` (VAD → STT → reply → TTS bridge) and
  `core/vision_runtime.py` (window polling plus rate-limited VLM scans).
* **Session** — `core/session.py` tracks turns, idle time, interruptions and
  proactive actions, and schedules summaries/pruning without interrupting a turn.
* **Diagnostics CLI** — `core/cli.py` (`vespera doctor|status|actions|memory|simulate`),
  plus hardware reporting and a disk guard.
* **Phone companion** — opt-in `--mobile` LAN server with an installable mobile
  web app, six-digit pairing exchanged for bearer tokens, per-address failure
  throttling, curated status, text chat through the orchestrator and a safe menu
  subset. No cloud endpoint, no CORS, JSON-only bodies with a hard size cap.
* **Overlay IPC** — real loopback WebSocket peers, hitmask ingestion, menu
  routing, `InMemoryOverlayServer` for tests and an honest `send()` that
  broadcasts and returns the accepted count.

### Changed

* The orchestrator wires settings, router, menu, session and runtime loops;
  proactive intents are executed through the router and their outcomes are
  published with the intent.
* `menu.select` accepts an optional `value` for sliders and choices.
* `vespera` is now the diagnostics CLI; the orchestrator remains available as
  `vespera-core` and `python -m core.orchestrator`.
* Version bumped to `0.2.0`.

### Fixed

* Menu toggles flip the current value instead of re-applying it.
* `core.hardware` reads `SYSTEMDRIVE` with the capitalisation ruff expects.

## [0.1.0] — 2026-12-02

First engineering scaffold. Python core is functional and tested; Windows-only
layers are implemented behind guarded imports and not yet executed on Windows.

### Added

* **Core** — asyncio priority event bus with typed envelopes, correlation ids,
  telemetry backpressure and handler isolation; barge-in controller with
  mid-sentence bookkeeping and cancellation epochs; VRAM + DDR5 residency
  scheduler with time-sliced bursts; adaptive frame-pacing governor; relationship
  and intimacy state machine; proactive behaviour engine; loopback IPC
  (WebSocket + shared-memory framing); structured JSON logging; hardware-tier and
  runtime configuration loaders.
* **Brain** — llama.cpp and loopback-only Ollama adapters, deterministic mock
  backend, GBNF grammar generation from JSON schema, schema validation and
  coercion, dynamic master prompt builder, SQLite episodic/semantic memory with
  vector recall, extractive and LLM summarisation, streaming reply-envelope
  parsing.
* **Voice** — energy VAD with hysteresis plus lazy Silero adapter, self-speech
  echo gate, utterance segmenter, Faster-Whisper adapter, viseme timeline and RMS
  envelope streaming with cancellation, XTTS-v2 adapter, GSMTC media reaction
  policy with resumable pause tokens.
* **Vision & desktop** — DXGI capture ring with frame budget, window/process
  telemetry and classification, time-sliced VLM analyser with tolerant JSON
  parsing, 60-action registry with risk gating and cooldowns, five-stage antics
  engine with en/ja/zh/es lines, global kill-switch with Win32 hotkey registration.
* **Avatar** — 52 ARKit blendshapes, 14 emotion presets, viseme mouth mapping,
  gaze and shader channels, blink simulation, relationship-gated wardrobe,
  alpha-mask hit-testing with hotspot classification, versioned overlay protocol
  and right-click menu specification, Godot 4.3 transparent host project.
* **Persistence** — LOCAL SYSTEM watchdog service definition, 500 ms named-pipe
  heartbeat monitor with re-arming, four Task Scheduler definitions
  (startup/logon/unlock/resume), installer guard script.
* **Packaging** — Inno Setup definition, PowerShell hardware preflight, power
  policy script, model downloader with SHA-256 gate, PyInstaller + ISCC build
  script, CI and tagged release workflows with checksums.
* **Docs** — README, architecture, state machines, desktop action catalog, installer
  guide, host protocol notes.

### Known limitations

* Godot overlay has not been opened or exported; per-pixel OS click-through needs
  a native hit-test shim.
* Model digests in `installer/models.json` are unpinned; release builds fail closed
  once configured.
* Real CUDA/ONNX/Whisper/XTTS/VLM inference, Win32 capture and control, the
  Windows service and the installer are unexecuted on Windows.
