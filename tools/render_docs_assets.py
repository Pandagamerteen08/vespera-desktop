#!/usr/bin/env python3
"""Render the SVG figures used by README.md and docs/.

The figures are *derived* from repository data — the VRAM chart reads
``config/hardware_profiles.json``, the same file ``core.vram.VRAMScheduler``
enforces — so the documentation cannot silently drift from the code. Generated
files are committed; ``--check`` fails when they are stale, and
``tests/test_docs_assets.py`` guards the same invariant in CI.

Usage::

    python -m tools.render_docs_assets            # write docs/assets/*.svg
    python -m tools.render_docs_assets --check    # exit 1 if a file is stale

Standard library only, deterministic output (no timestamps, no randomness), so
two runs on two machines produce byte-identical files.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import sys
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"
PROFILES_PATH = ROOT / "config" / "hardware_profiles.json"

FONT = "'Segoe UI', ui-sans-serif, system-ui, -apple-system, 'Helvetica Neue', Arial, sans-serif"
MONO = "'Cascadia Code', 'SF Mono', ui-monospace, Consolas, 'Liberation Mono', monospace"

BG = "#141017"
PANEL = "#1d1824"
PANEL_ALT = "#241c2d"
LINE = "#322a3d"
TEXT = "#f4edf7"
MUTED = "#a99ab5"
ROSE = "#ff7a9c"
AMBER = "#ffc27a"
MINT = "#7ee0b0"
SKY = "#7fb4ff"
VIOLET = "#b48eff"


# ---------------------------------------------------------------------------
# tiny SVG primitives
# ---------------------------------------------------------------------------
def rect(
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    fill: str = PANEL,
    stroke: str = LINE,
    rx: float = 14,
    width: float = 1.4,
    dash: str | None = None,
    opacity: float | None = None,
) -> str:
    extra = ""
    if dash:
        extra += f' stroke-dasharray="{dash}"'
    if opacity is not None:
        extra += f' opacity="{opacity}"'
    return (
        f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="{rx:g}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="{width:g}"{extra}/>'
    )


def text(
    x: float,
    y: float,
    content: str,
    *,
    size: float = 14,
    fill: str = TEXT,
    anchor: str = "start",
    weight: int = 400,
    family: str = FONT,
    opacity: float | None = None,
    spacing: float | None = None,
) -> str:
    extra = ""
    if opacity is not None:
        extra += f' opacity="{opacity}"'
    if spacing is not None:
        extra += f' letter-spacing="{spacing:g}"'
    return (
        f'<text x="{x:g}" y="{y:g}" font-family="{family}" font-size="{size:g}" '
        f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}"{extra}>'
        f"{escape(content)}</text>"
    )


def path(
    d: str,
    *,
    stroke: str = LINE,
    width: float = 1.8,
    dash: str | None = None,
    marker: str | None = None,
    opacity: float | None = None,
) -> str:
    extra = ""
    if dash:
        extra += f' stroke-dasharray="{dash}"'
    if marker:
        extra += f' marker-end="url(#{marker})"'
    if opacity is not None:
        extra += f' opacity="{opacity}"'
    return (
        f'<path d="{d}" fill="none" stroke="{stroke}" stroke-width="{width:g}" '
        f'stroke-linecap="round"{extra}/>'
    )


def line(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    stroke: str = LINE,
    width: float = 1.6,
    dash: str | None = None,
    marker: str | None = None,
) -> str:
    extra = ""
    if dash:
        extra += f' stroke-dasharray="{dash}"'
    if marker:
        extra += f' marker-end="url(#{marker})"'
    return (
        f'<line x1="{x1:g}" y1="{y1:g}" x2="{x2:g}" y2="{y2:g}" stroke="{stroke}" '
        f'stroke-width="{width:g}" stroke-linecap="round"{extra}/>'
    )


def _markers() -> str:
    def marker(name: str, color: str) -> str:
        return (
            f'<marker id="{name}" viewBox="0 0 10 10" refX="8" refY="5" '
            f'markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
            f'<path d="M0 0 L9 5 L0 10 z" fill="{color}"/></marker>'
        )

    return (
        "<defs>"
        + marker("arrow", MUTED)
        + marker("arrow-rose", ROSE)
        + marker("arrow-mint", MINT)
        + marker("arrow-sky", SKY)
        + marker("arrow-violet", VIOLET)
        + "</defs>"
    )


def canvas(width: int, height: int, title: str, body: list[str]) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}">'
        f"<title>{escape(title)}</title>"
        + _markers()
        + f'<rect width="{width}" height="{height}" fill="{BG}"/>'
        + "".join(body)
        + "</svg>\n"
    )


def card(
    x: float,
    y: float,
    w: float,
    h: float,
    heading: str,
    lines: list[str],
    *,
    accent: str = ROSE,
    heading_size: float = 15,
    body_size: float = 12,
    fill: str = PANEL,
) -> list[str]:
    out = [
        rect(x, y, w, h, fill=fill),
        f'<rect x="{x:g}" y="{y + 14:g}" width="3" height="{h - 28:g}" rx="1.5" fill="{accent}"/>',
        text(x + 18, y + 30, heading, size=heading_size, weight=650),
    ]
    for index, entry in enumerate(lines):
        out.append(
            text(x + 18, y + 30 + 20 + index * 16, entry, size=body_size, fill=MUTED)
        )
    return out


# ---------------------------------------------------------------------------
# figure 1 — process and data flow
# ---------------------------------------------------------------------------
def architecture() -> str:
    body: list[str] = [
        text(56, 66, "Vespera", size=30, weight=700),
        text(56, 96, "process and data flow on a single Windows 11 machine", size=15, fill=MUTED),
        text(
            1544,
            66,
            "no outbound sockets anywhere in the tree",
            size=13,
            fill=MINT,
            anchor="end",
            family=MONO,
        ),
        text(1544, 88, "loopback WebSocket · named pipe · LAN HTTP", size=12.5, fill=MUTED, anchor="end"),
    ]

    # inputs
    inputs = [
        ("Microphone", ["energy + Silero VAD", "16 kHz mono · self-speech gate"]),
        ("Screen", ["DXGI desktop duplication", "window + process telemetry"]),
        ("Windows & media", ["focus, idle time, battery", "GSMTC now-playing"]),
        ("Right-click menu", ["menu.select + value", "same ids from the phone"]),
    ]
    for index, (heading, lines) in enumerate(inputs):
        body += card(48, 160 + index * 102, 252, 84, heading, lines, accent=SKY, heading_size=14)

    # core panel
    body.append(rect(340, 150, 768, 568, fill=PANEL_ALT, stroke=LINE, rx=20))
    body += [
        text(364, 186, "VesperaCore", size=17, weight=700),
        text(364, 208, "Python 3.11 · asyncio · standard user · restarts on crash", size=12, fill=MUTED),
        rect(360, 222, 728, 48, fill=PANEL, stroke=LINE, rx=12),
        text(
            724,
            251,
            "priority event bus · barge-in epochs · telemetry backpressure",
            size=12.5,
            fill=TEXT,
            anchor="middle",
            family=MONO,
        ),
    ]
    core_cards = [
        ("brain", ["llama.cpp / loopback Ollama", "GBNF + schema decoding", "SQLite episodes, facts, vectors"], ROSE),
        ("voice", ["Silero VAD · Faster-Whisper", "XTTS-v2 + viseme timeline", "echo gate · cancellation"], AMBER),
        ("vision_desktop", ["DXGI capture ring", "time-sliced VLM · telemetry", "60 gated actions · antics"], SKY),
        ("avatar_3d", ["52 ARKit blendshapes", "wardrobe · gaze · hit-test", "overlay protocol v1"], VIOLET),
        ("router · menu · settings", ["kill-switch → risk → cooldown", "audit deque · confirmations", "atomic JSON overrides"], MINT),
        ("runtime layer", ["avatar / voice / vision loops", "session · proactive (15 s)", "MobileBridge for the phone"], ROSE),
    ]
    for index, (heading, lines, accent) in enumerate(core_cards):
        column = index % 2
        row = index // 2
        body += card(
            360 + column * 368,
            282 + row * 126,
            352,
            112,
            heading,
            lines,
            accent=accent,
            heading_size=14,
            body_size=11.5,
        )
    body.append(
        text(
            1072,
            700,
            "VRAM 7350 / 8192 MB · 30 / 60 / 120 FPS",
            size=11.5,
            fill=MUTED,
            anchor="end",
            family=MONO,
        )
    )

    # outputs
    outputs = [
        (
            160,
            118,
            "Overlay host (Godot 4.3)",
            ["transparent, always-on-top, per-monitor", "ws://127.0.0.1:8788", "resolution + frame cap"],
            VIOLET,
        ),
        (296, 96, "Speakers", ["XTTS-v2 stream · visemes", "WASAPI out, volume aware"], AMBER),
        (410, 96, "Desktop", ["windows, cursor, media, volume", "risk ≤ control level"], SKY),
        (524, 96, "Phone (opt-in)", ["Vespera Pocket · :8790", "bearer token · LAN only"], MINT),
    ]
    for y, height, heading, lines, accent in outputs:
        body += card(1152, y, 400, height, heading, lines, accent=accent, heading_size=14)

    # input bus
    body += [
        line(300, 202, 318, 202, stroke=SKY, width=1.4),
        line(300, 304, 318, 304, stroke=SKY, width=1.4),
        line(300, 406, 318, 406, stroke=SKY, width=1.4),
        line(300, 508, 318, 508, stroke=SKY, width=1.4),
        line(318, 202, 318, 508, stroke=SKY, width=1.4),
        line(318, 460, 338, 460, stroke=SKY, width=1.8, marker="arrow-sky"),
        text(324, 546, "events", size=11, fill=SKY, family=MONO),
        # output bus
        line(1108, 460, 1130, 460, stroke=VIOLET, width=1.8),
        line(1130, 219, 1130, 572, stroke=VIOLET, width=1.4),
        line(1130, 219, 1150, 219, stroke=VIOLET, width=1.4, marker="arrow-violet"),
        line(1130, 344, 1150, 344, stroke=AMBER, width=1.4, marker="arrow"),
        line(1130, 458, 1150, 458, stroke=SKY, width=1.4, marker="arrow"),
        line(1130, 572, 1150, 572, stroke=MINT, width=1.4, marker="arrow-mint"),
    ]

    # watchdog
    body += [
        rect(48, 760, 1504, 112, fill=PANEL_ALT, rx=18),
        text(76, 800, "VesperaWatchdogService", size=16, weight=650),
        text(76, 824, "LOCAL SYSTEM · auto-start", size=12, fill=MUTED),
        text(76, 846, "500 ms named-pipe heartbeat · one restart per crash, exponential backoff", size=12, fill=MUTED),
        text(
            1524,
            800,
            "4 Task Scheduler backstops",
            size=12,
            fill=MINT,
            anchor="end",
            family=MONO,
        ),
        text(1524, 824, "startup · logon · unlock · resume", size=12, fill=MUTED, anchor="end"),
        line(724, 760, 724, 720, stroke=MUTED, width=1.4, dash="5 5", marker="arrow"),
        text(738, 744, "heartbeat / restart", size=11, fill=MUTED, family=MONO),
    ]

    body.append(
        text(
            56,
            900,
            "The overlay renders, the watchdog supervises, the installer installs — only the core makes policy decisions.",
            size=12,
            fill=MUTED,
        )
    )
    return canvas(1600, 920, "Vespera: process and data flow", body)


# ---------------------------------------------------------------------------
# figure 2 — one voice turn
# ---------------------------------------------------------------------------
def turn_pipeline() -> str:
    stages = [
        ("1 · VAD onset", ["energy + hysteresis", "Silero (lazy ONNX)", "priority 0"], SKY),
        ("2 · Barge-in", ["epoch++ · cancel TTS", "cancel token stream", "priority 0"], ROSE),
        ("3 · Transcribe", ["Faster-Whisper", "segment + language", "priority 1"], AMBER),
        ("4 · Compose", ["persona · memory", "permissions · context", "priority 1"], VIOLET),
        ("5 · Generate", ["llama.cpp + GBNF", "streamed tokens", "priority 1"], MINT),
        ("6 · Speak", ["XTTS + visemes", "overlay + speakers", "priority 1"], ROSE),
    ]
    body: list[str] = [
        text(56, 64, "One voice turn, end to end", size=26, weight=700),
        text(
            56,
            94,
            "Priorities are the bus values from core/events.py. A barge-in invalidates the epoch, so late chunks cannot speak.",
            size=13,
            fill=MUTED,
        ),
    ]
    for index, (heading, lines, accent) in enumerate(stages):
        x = 56 + index * 256
        body.append(rect(x, 150, 216, 128, fill=PANEL))
        body.append(f'<circle cx="{x + 22:g}" cy="{176:g}" r="4" fill="{accent}"/>')
        body.append(text(x + 36, 181, heading, size=14, weight=650))
        for line_index, entry in enumerate(lines):
            body.append(text(x + 18, 208 + line_index * 17, entry, size=11.5, fill=MUTED))
        if index < len(stages) - 1:
            body.append(
                line(x + 216, 214, x + 252, 214, stroke=accent, width=1.8, marker="arrow")
            )

    events = [
        ("USER_SPEECH_START", "p0 · never dropped"),
        ("ASSISTANT_INTERRUPTED", "spoken prefix recorded"),
        ("TRANSCRIPT", "role, language, confidence"),
        ("LLM_REQUEST", "grammar attached"),
        ("ASSISTANT_TOKEN", "cancellable stream"),
        ("TTS_FIRST_CHUNK", "audio + viseme out"),
    ]
    body.append(text(56, 322, "events published", size=12, fill=MUTED, family=MONO, spacing=0.6))
    for index, (event, note) in enumerate(events):
        x = 56 + index * 256
        body.append(text(x, 348, event, size=10.5, fill=TEXT, family=MONO))
        body.append(text(x, 366, note, size=10.5, fill=MUTED))

    rules = [
        "Late chunks are harmless: each producer carries a turn id, and the epoch rejects stale writes.",
        "A barge-in keeps the spoken prefix, the mid-sentence flag and a reaction hint for the persona.",
        "Priority 0 is never dropped; only telemetry may shed under queue pressure.",
        "Grammar-constrained decoding cannot miss the envelope; a bad decode falls back to prose.",
    ]
    body += [rect(56, 398, 1488, 150, fill=PANEL_ALT, rx=18)]
    body.append(text(80, 430, "hard rules", size=12, fill=ROSE, family=MONO, spacing=1.2))
    for index, rule in enumerate(rules):
        column = index % 2
        row = index // 2
        body.append(f'<circle cx="{88 + column * 736:g}" cy="{454 + row * 42:g}" r="3" fill="{MUTED}"/>')
        body.append(text(102 + column * 736, 459 + row * 42, rule, size=11.5, fill=TEXT))

    body.append(
        text(
            56,
            586,
            "Everything above is transport-agnostic and unit tested: the voice runtime uses the same controller with fake audio.",
            size=12,
            fill=MUTED,
        )
    )
    return canvas(1600, 620, "One Vespera voice turn, end to end", body)


# ---------------------------------------------------------------------------
# figure 3 — VRAM budget, read from config/hardware_profiles.json
# ---------------------------------------------------------------------------
def vram_budget() -> str:
    profiles = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))["profiles"]
    tier = profiles["tier_1_16gb_8vram"]
    residency: dict[str, list[int]] = tier["residency_mb"]
    total = int(tier["vram_total_mb"])
    ceiling = int(tier["vram_ceiling_mb"])
    headroom = int(tier["vram_headroom_mb"])

    steady = [
        ("avatar_3d", residency["avatar_3d"][1], ROSE),
        ("brain_llm", residency["brain_llm"][0], VIOLET),
        ("voice_stt", residency["voice_stt"][0], MINT),
        ("voice_tts", residency["voice_tts"][0], AMBER),
    ]
    burst_mb = int(residency["vision_vlm"][0])
    steady_mb = sum(entry[1] for entry in steady)
    peak_mb = steady_mb - steady[-1][1] + burst_mb  # TTS is evicted during a burst

    x0, x1 = 150, 1420
    scale = (x1 - x0) / total

    def px(mb: float) -> float:
        return x0 + mb * scale

    body: list[str] = [
        text(56, 64, "Tier 1 VRAM budget", size=26, weight=700),
        text(
            56,
            94,
            f"{total} MB total on the RTX 4060 Laptop. Steady state {steady_mb} MB; a vision burst peaks at {peak_mb} MB.",
            size=13,
            fill=MUTED,
        ),
        line(x0, 214, x1, 214, stroke=LINE, width=1.2),
    ]

    for tick in (0, 2048, 4096, 6144, 8192):
        body.append(line(px(tick), 208, px(tick), 220, stroke=LINE, width=1.2))
        body.append(
            text(px(tick), 200, f"{tick}", size=11, fill=MUTED, anchor="middle", family=MONO)
        )

    body.append(rect(x0, 240, x1 - x0, 96, fill=PANEL, stroke=LINE, rx=10))
    cursor = 0.0
    for name, mb, accent in steady:
        body.append(
            f'<rect x="{px(cursor):g}" y="240" width="{max(mb * scale, 1):g}" height="96" '
            f'fill="{accent}" opacity="0.82"/>'
        )
        label = name.replace("brain_llm", "LLM").replace("voice_", "").replace("avatar_3d", "avatar")
        if mb * scale > 120:
            body.append(
                text(
                    px(cursor) + (mb * scale) / 2,
                    286,
                    label,
                    size=13,
                    weight=650,
                    fill="#1a0d14",
                    anchor="middle",
                )
            )
            body.append(
                text(
                    px(cursor) + (mb * scale) / 2,
                    306,
                    f"{mb} MB",
                    size=11,
                    fill="#1a0d14",
                    anchor="middle",
                    family=MONO,
                )
            )
        else:
            body.append(
                text(px(cursor) + (mb * scale) / 2, 282, "STT", size=11, weight=650, fill="#1a0d14", anchor="middle")
            )
            body.append(
                text(px(cursor) + (mb * scale) / 2, 298, f"{mb}", size=10, fill="#1a0d14", anchor="middle", family=MONO)
            )
        cursor += mb

    body.append(
        f'<rect x="{px(steady_mb - steady[-1][1]):g}" y="240" width="{burst_mb * scale:g}" '
        f'height="96" fill="{ROSE}" opacity="0.18" stroke="{ROSE}" stroke-width="1.4" stroke-dasharray="6 4" rx="6"/>'
    )
    body.append(
        text(
            px(steady_mb - steady[-1][1]) + (burst_mb * scale) / 2,
            292,
            f"VLM burst {burst_mb} MB",
            size=11.5,
            fill=ROSE,
            anchor="middle",
            weight=650,
        )
    )
    body.append(
        line(px(ceiling), 226, px(ceiling), 336, stroke=ROSE, width=1.4, dash="4 4")
    )
    body.append(
        text(px(ceiling), 356, f"application ceiling {ceiling} MB", size=11, fill=ROSE, anchor="middle", family=MONO)
    )
    body.append(
        rect(px(ceiling), 240, (total - ceiling) * scale, 96, fill=PANEL_ALT, stroke=LINE, rx=6, dash="3 3")
    )
    body.append(
        text(
            px(ceiling) + (total - ceiling) * scale / 2,
            288,
            f"{headroom}",
            size=11,
            fill=MUTED,
            anchor="middle",
            family=MONO,
        )
    )
    body.append(
        text(
            px(ceiling) + (total - ceiling) * scale / 2,
            304,
            "headroom",
            size=9.5,
            fill=MUTED,
            anchor="middle",
        )
    )

    body.append(text(56, 404, "residency ranges enforced by core.vram", size=12, fill=MUTED, family=MONO, spacing=0.6))
    legend = [
        ("avatar_3d", residency["avatar_3d"], ROSE, "VRM scene, shaders, blend buffers"),
        ("brain_llm", residency["brain_llm"], VIOLET, "Qwen2.5-7B Q4_K_M, 8k ctx, q8_0 KV"),
        ("voice_stt", residency["voice_stt"], MINT, "faster-whisper small, int8_float16"),
        ("voice_tts", residency["voice_tts"], AMBER, "XTTS-v2 fp16 — evicted during bursts"),
        ("vision_vlm", residency["vision_vlm"], ROSE, "Qwen2.5-VL 3B, time-sliced lease"),
        ("embeddings_vad", residency["embeddings_vad"], MUTED, "ONNX on CPU, never on the GPU"),
    ]
    for index, (name, span, accent, note) in enumerate(legend):
        column = index % 2
        row = index // 2
        x = 56 + column * 736
        y = 434 + row * 34
        body.append(f'<rect x="{x:g}" y="{y - 11:g}" width="14" height="14" rx="4" fill="{accent}" opacity="0.85"/>')
        body.append(text(x + 24, y, name, size=12, family=MONO))
        body.append(text(x + 148, y, f"{span[0]}–{span[1]} MB", size=12, fill=TEXT, family=MONO))
        body.append(text(x + 268, y, note, size=11.5, fill=MUTED))

    body.append(
        text(
            56,
            574,
            "Source: config/hardware_profiles.json — the same file the scheduler, the installer and this figure read.",
            size=12,
            fill=MUTED,
        )
    )
    return canvas(1500, 600, "Tier 1 VRAM budget", body)


# ---------------------------------------------------------------------------
# figure 4 — Pocket request path
# ---------------------------------------------------------------------------
def pocket_flow() -> str:
    body: list[str] = [
        text(56, 64, "Vespera Pocket", size=26, weight=700),
        text(
            56,
            94,
            "The phone renders UI only. Every reply is produced by the desktop core, and the token never leaves the LAN.",
            size=13,
            fill=MUTED,
        ),
    ]
    steps = [
        ("iPhone / Android", ["Safari or Chrome", "Add to Home Screen", "PWA — no app store"], MINT),
        ("Static shell", ["GET / · /app.css", "/app.js · PNG icons", "CSP, no CORS headers"], SKY),
        ("Pair once", ["POST /api/pair", "6-digit code from the PC", "→ bearer token, 7 days"], ROSE),
        ("Authenticated API", ["X-Vespera-Token", "/api/status · chat · menu", "8 KiB JSON cap"], VIOLET),
        ("MobileBridge", ["run_coroutine_threadsafe", "onto the core event loop", "SQLite stays single-threaded"], AMBER),
    ]
    for index, (heading, lines, accent) in enumerate(steps):
        x = 56 + index * 288
        body.append(rect(x, 150, 264, 128, fill=PANEL))
        body.append(f'<circle cx="{x + 20:g}" cy="{172:g}" r="4" fill="{accent}"/>')
        body.append(text(x + 32, 177, heading, size=14, weight=650))
        for line_index, entry in enumerate(lines):
            body.append(text(x + 18, 206 + line_index * 19, entry, size=11.5, fill=MUTED))
        if index < len(steps) - 1:
            body.append(line(x + 264, 214, x + 284, 214, stroke=accent, width=1.8, marker="arrow"))

    body += [
        line(1408, 278, 1408, 372, stroke=AMBER, width=1.8, marker="arrow"),
        rect(56, 374, 1432, 108, fill=PANEL_ALT, rx=18),
        text(80, 410, "VesperaCore", size=16, weight=700),
        text(
            80,
            436,
            "persona · relationship state · SQLite memory · llama.cpp · XTTS — the same objects the desktop menu drives",
            size=12,
            fill=MUTED,
        ),
        text(80, 458, "no model loads on the phone, and the status payload never contains a filesystem path", size=12, fill=MUTED),
        line(56, 428, 30, 428, stroke=MINT, width=1.8),
        line(30, 428, 30, 214, stroke=MINT, width=1.8),
        line(30, 214, 54, 214, stroke=MINT, width=1.8, marker="arrow-mint"),
        text(40, 470, "reply", size=10.5, fill=MINT, family=MONO),
        # denial path
        line(1024, 278, 1024, 512, stroke=ROSE, width=1.4, dash="5 5"),
        rect(56, 512, 560, 62, fill=PANEL, stroke=ROSE, rx=12, dash="5 5"),
        text(78, 538, "no token, bad code or expired token", size=12.5, weight=650, fill=ROSE),
        text(78, 558, "401 · 8 failures per minute per address, then lockout", size=11, fill=MUTED),
        text(
            56,
            604,
            "LAN only. Do not port-forward :8790. Stop the process — or hit Ctrl+Alt+Shift+Backspace — when you are done.",
            size=12,
            fill=MUTED,
        ),
    ]
    return canvas(1500, 630, "Vespera Pocket request path", body)


# ---------------------------------------------------------------------------
# figure 5 — memory, backups and the restore path
# ---------------------------------------------------------------------------
def data_model() -> str:
    tables = [
        ("episodes", "every turn and observation"),
        ("facts", "subject · predicate · object"),
        ("summaries", "rolling narrative covers"),
        ("vectors", "float32 embeddings"),
        ("meta", "relationship, tier, schema"),
    ]
    body: list[str] = [
        text(56, 64, "Memory, backups and the way back", size=26, weight=700),
        text(
            56,
            94,
            "One SQLite file is the whole relationship. There is no cloud copy, so the snapshot path is part of the design.",
            size=13,
            fill=MUTED,
        ),
        rect(56, 140, 720, 400, fill=PANEL_ALT, rx=20),
        text(84, 178, "vespera_state.db", size=17, weight=700, family=MONO),
        text(84, 200, "SQLite · WAL · one writer, no server", size=12, fill=MUTED),
    ]
    for index, (name, note) in enumerate(tables):
        y = 224 + index * 62
        body.append(rect(84, y, 664, 52, fill=PANEL, rx=10))
        body.append(text(100, y + 22, name, size=13, weight=650, family=MONO))
        body.append(text(220, y + 22, note, size=12, fill=MUTED))
        body.append(text(730, y + 22, "→", size=12, fill=ROSE, anchor="end", family=MONO))

    # backup column
    body += [
        rect(824, 140, 520, 400, fill=PANEL_ALT, rx=20),
        text(852, 178, "backups/", size=17, weight=700, family=MONO),
        text(852, 200, "VACUUM INTO · SHA-256 sidecar · rotate to 7", size=12, fill=MUTED),
    ]
    for index, (label, stamp) in enumerate(
        [("newest", "-221320"), ("previous", "-214005"), ("older", "-205112")]
    ):
        y = 224 + index * 62
        body.append(rect(852, y, 464, 52, fill=PANEL, rx=10))
        body.append(
            text(868, y + 22, f"vespera-memory-20261203{stamp}-{label}.db", size=12, family=MONO)
        )
        body.append(text(868, y + 40, ".sha256 verified on every restore", size=10.5, fill=MUTED))

    body += [
        line(776, 320, 850, 320, stroke=MINT, width=1.8, marker="arrow-mint"),
        text(788, 308, "create", size=10.5, fill=MINT, anchor="middle", family=MONO),
        line(850, 470, 776, 470, stroke=ROSE, width=1.8, marker="arrow-rose"),
        text(814, 492, "restore (refused on a digest mismatch)", size=10.5, fill=ROSE, anchor="middle"),
        # retention note
        rect(56, 566, 1288, 60, fill=PANEL, rx=14),
        text(
            84,
            602,
            "create() is throttled to one snapshot per 15 minutes unless forced; restore writes atomically through os.replace.",
            size=12,
            fill=TEXT,
        ),
        text(
            56,
            656,
            "Source: brain/memory.py (schema) and core/backup.py (snapshot policy). tests/test_docs_assets.py checks every table name above still exists in the code.",
            size=11.5,
            fill=MUTED,
        ),
    ]
    return canvas(1400, 690, "Memory model and backup path", body)


# ---------------------------------------------------------------------------
# figure 6 — how a day becomes a personality
# ---------------------------------------------------------------------------
def personality_loop() -> str:
    body: list[str] = [
        text(56, 64, "How a day becomes a personality", size=26, weight=700),
        text(
            56,
            94,
            "Four small readers, one persistent state, three outputs. Nothing here is a cloud call.",
            size=13,
            fill=MUTED,
        ),
    ]
    inputs = [
        ("What you said", ["affect lexicon", "valence · arousal", "→ interaction"], ROSE),
        ("What you did", ["window samples", "→ focus budget", "→ routine weights"], SKY),
        ("What you marked", ["birthday · deadline", "ritual · anniversary", "stored as facts"], AMBER),
        ("What she wrote", ["daily entry", "JSONL, local", "one per day"], MINT),
    ]
    for index, (heading, lines, accent) in enumerate(inputs):
        body += card(56, 140 + index * 108, 340, 92, heading, lines, accent=accent, heading_size=14)

    body += [
        rect(500, 140, 300, 424, fill=PANEL_ALT, rx=20),
        text(650, 176, "state", size=13, fill=ROSE, anchor="middle", family=MONO, spacing=1.6),
        text(650, 206, "relationship", size=15, weight=650, anchor="middle"),
        text(650, 228, "affection · trust · irritation", size=11.5, fill=MUTED, anchor="middle"),
        text(650, 274, "habits", size=15, weight=650, anchor="middle"),
        text(650, 296, "24h × 7d, decayed", size=11.5, fill=MUTED, anchor="middle"),
        text(650, 342, "timeline", size=15, weight=650, anchor="middle"),
        text(650, 364, "dates that survive restarts", size=11.5, fill=MUTED, anchor="middle"),
        text(650, 410, "journal", size=15, weight=650, anchor="middle"),
        text(650, 432, "her own record of it", size=11.5, fill=MUTED, anchor="middle"),
        text(650, 486, "SQLite + JSONL", size=11.5, fill=MUTED, anchor="middle", family=MONO),
        text(650, 510, "backed up nightly", size=11.5, fill=MUTED, anchor="middle"),
    ]
    for source_index in range(4):
        y = 186 + source_index * 108
        body.append(
            path(
                f"M396 {y} C 440 {y}, 460 {y}, 498 {y}",
                stroke=MUTED,
                width=1.4,
                marker="arrow",
            )
        )

    outputs = [
        ("Prompt rules", ["anniversary today?", "callback worth saying", "active app · tone"], ROSE),
        ("Proactive gate", ["budget 0 during deep work", "routine predicts the hour", "callback otherwise"], SKY),
        ("Eyes on it", ["vespera status", "vespera journal", "loopback dashboard"], MINT),
    ]
    for index, (heading, lines, accent) in enumerate(outputs):
        body += card(900, 160 + index * 132, 400, 108, heading, lines, accent=accent, heading_size=14)
        y = 214 + index * 132
        body.append(
            path(f"M800 340 C 850 340, 860 {y}, 898 {y}", stroke=accent, width=1.4, marker="arrow")
        )

    body += [
        text(
            56,
            604,
            "Every arrow is a function call with an injected clock. No reader knows about the others, which is why each one has its own test file.",
            size=12,
            fill=MUTED,
        ),
    ]
    return canvas(1360, 640, "How a day becomes a personality", body)


# ---------------------------------------------------------------------------
# figure 7 — the listening window
# ---------------------------------------------------------------------------
def activation_flow() -> str:
    states = [
        ("IDLE", ["microphone open", "no turn in flight"], MUTED),
        ("ARMED", ["heard a voice", "waiting to know if it was for her"], SKY),
        ("LISTENING", ["window open", "collecting the command"], AMBER),
        ("COMMAND", ["emitted to the core", "window closed"], MINT),
    ]
    body: list[str] = [
        text(56, 64, "The listening window", size=26, weight=700),
        text(
            56,
            94,
            "A wake word is not a keyword in a string: it opens a window, and the window has an end.",
            size=13,
            fill=MUTED,
        ),
    ]
    for index, (name, lines, accent) in enumerate(states):
        x = 56 + index * 330
        body.append(rect(x, 150, 280, 118, fill=PANEL))
        body.append(f'<circle cx="{x + 20:g}" cy="174" r="4" fill="{accent}"/>')
        body.append(text(x + 32, 179, name, size=15, weight=700, family=MONO))
        for line_index, entry in enumerate(lines):
            body.append(text(x + 18, 208 + line_index * 18, entry, size=11.5, fill=MUTED))
        if index < len(states) - 1:
            body.append(text(x + 300, 200, "→", size=16, fill=accent, anchor="middle"))
            body.append(
                text(x + 300, 222, "speech" if index < 2 else "end", size=10, fill=MUTED, anchor="middle")
            )

    body += [
        rect(386, 336, 280, 96, fill=PANEL, stroke=ROSE, dash="6 4"),
        text(406, 366, "TIMEOUT", size=15, weight=700, fill=ROSE, family=MONO),
        text(406, 392, "no speech inside the window,", size=11.5, fill=MUTED),
        text(406, 410, "or silence after a partial one", size=11.5, fill=MUTED),
        path("M526 270 C 526 300, 526 310, 526 332", stroke=ROSE, width=1.5, dash="5 4", marker="arrow-rose"),
        text(540, 306, "window expires", size=10.5, fill=ROSE),
        rect(56, 336, 280, 96, fill=PANEL, stroke=MUTED, dash="4 4"),
        text(76, 366, "TOO SHORT", size=13, weight=650, fill=MUTED, family=MONO),
        text(76, 392, "a two-character command is", size=11, fill=MUTED),
        text(76, 410, "dropped, not sent", size=11, fill=MUTED),
        path("M196 270 C 196 300, 196 306, 196 332", stroke=MUTED, width=1.4, dash="4 4", marker="arrow"),
        text(
            56,
            486,
            "Every exit returns to IDLE. A command is emitted once and the flow is already back to IDLE, so a second transcript cannot feed a finished window.",
            size=12,
            fill=TEXT,
        ),
        text(
            56,
            520,
            "Source: voice/activation.py · 33 tests over every transition, including the expired window and the stuck microphone.",
            size=11.5,
            fill=MUTED,
        ),
    ]
    return canvas(1420, 560, "The listening window: idle, armed, listening, command", body)


# ---------------------------------------------------------------------------
# generated reference document
# ---------------------------------------------------------------------------
REFERENCE_NAME = "REFERENCE.md"
PACKAGES: tuple[tuple[str, str], ...] = (
    ("core", "orchestration, policy and I/O"),
    ("brain", "language model, prompt, memory"),
    ("voice", "VAD, recognition, synthesis, wake word"),
    ("vision_desktop", "capture, telemetry, actions, focus"),
    ("avatar_3d", "expressions, wardrobe, hit-testing, protocol"),
    ("watchdog", "supervision and Task Scheduler"),
)


def _public_names(module: Any) -> list[str]:
    declared = getattr(module, "__all__", None)
    if declared is not None:
        return list(declared)
    names = []
    for name, value in vars(module).items():
        if name.startswith("_") or inspect.ismodule(value):
            continue
        names.append(name)
    return sorted(names)


def _module_rows(package: str) -> list[tuple[str, int, int, str]]:
    rows: list[tuple[str, int, int, str]] = []
    for path in sorted((ROOT / package).glob("*.py")):
        if path.name == "__init__.py":
            continue
        module = importlib.import_module(f"{package}.{path.stem}")
        lines = len(path.read_text(encoding="utf-8").splitlines())
        summary = (inspect.getdoc(module) or "").splitlines()
        title = summary[0].replace("|", "\\|") if summary else "—"
        rows.append((path.name, len(_public_names(module)), lines, title))
    return rows


def reference_text() -> str:
    """A module catalogue built by importing the code, never by hand."""

    lines = [
        "# Reference",
        "",
        "> Generated by `python -m tools.render_docs_assets` from the code itself.",
        "> Do not edit by hand: `tests/test_docs_assets.py` fails when this file drifts",
        "> from the modules it describes.",
        "",
        "## Packages",
        "",
        "| Package | Modules | Lines | Responsibility |",
        "| --- | ---: | ---: | --- |",
    ]
    catalogues: dict[str, list[tuple[str, int, int, str]]] = {}
    for package, purpose in PACKAGES:
        rows = _module_rows(package)
        catalogues[package] = rows
        lines.append(
            f"| `{package}/` | {len(rows)} | {sum(row[2] for row in rows):,} | {purpose} |"
        )
    total_modules = sum(len(rows) for rows in catalogues.values())
    total_lines = sum(row[2] for rows in catalogues.values() for row in rows)
    lines += [
        f"| **total** | **{total_modules}** | **{total_lines:,}** | |",
        "",
        "Counts cover module files only (a package's `__init__.py` is not a module).",
        "",
    ]
    for package, _purpose in PACKAGES:
        rows = catalogues[package]
        lines += [
            f"## `{package}/`",
            "",
            "| Module | Exports | Lines | First line of its docstring |",
            "| --- | ---: | ---: | --- |",
        ]
        for name, exports, count, title in rows:
            lines.append(f"| `{package}/{name}` | {exports} | {count:,} | {title} |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------
FIGURES = {
    "architecture.svg": architecture,
    "turn-pipeline.svg": turn_pipeline,
    "vram-budget.svg": vram_budget,
    "pocket-flow.svg": pocket_flow,
    "data-model.svg": data_model,
    "personality-loop.svg": personality_loop,
    "activation-flow.svg": activation_flow,
}


def render_all() -> dict[str, str]:
    """Return every figure as text, keyed by filename."""

    return {name: builder() for name, builder in FIGURES.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if a committed figure is stale")
    parser.add_argument("--out", type=Path, default=ASSETS, help="output directory")
    args = parser.parse_args(argv)

    documents: dict[Path, str] = {args.out / name: svg for name, svg in render_all().items()}
    documents[args.out.parent / REFERENCE_NAME] = reference_text()

    stale: list[str] = []
    for target, body in documents.items():
        if args.check:
            current: Any = target.read_text(encoding="utf-8") if target.exists() else None
            if current != body:
                stale.append(target.name)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        print(f"wrote {target.relative_to(ROOT) if target.is_relative_to(ROOT) else target}")

    if stale:
        print("stale figures: " + ", ".join(stale), file=sys.stderr)
        print("run: python -m tools.render_docs_assets", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
