# Vespera state machines

Three independent machines drive behaviour: **relationship**, **conversation
turn** and **permissions/antics**. They are deliberately separate so a mood can
change without changing what she is allowed to do.

---

## 1. Relationship and intimacy

State (`core/relationship.py`), all axes in `[0, 1]`, persisted in
`vespera_state.db → meta.relationship_state`:

| Axis | Meaning | Initial |
| --- | --- | --- |
| `affection` | how much she likes him | 0.15 |
| `trust` | emotional safety and openness | 0.12 |
| `possessiveness` | need to keep his attention | 0.20 |
| `jealousy` | reaction to rivals / neglect | 0.10 |
| `irritation_anger` | current anger | 0.05 |
| `tsundere_defensiveness` | reluctance to admit feelings | 0.70 |

Derived values:

* `bond = 0.6·affection + 0.4·trust`
* intimacy tier from bond thresholds `0.22 / 0.42 / 0.60 / 0.75 / 0.90`
* persona dials normalise `tsundere`, `dere`, `yandere` weights for the prompt

### Interaction deltas

| Interaction | affection | trust | possess. | jealousy | irritation | tsundere |
| --- | --- | --- | --- | --- | --- | --- |
| compliment | +0.05 | +0.015 | — | — | −0.03 | +0.04 |
| tease back | +0.035 | +0.02 | +0.01 | — | — | +0.025 |
| apology | +0.015 | +0.04 | — | — | −0.18 | — |
| insult | −0.07 | −0.06 | — | +0.03 | +0.18 | +0.10 |
| quality conversation | +0.03 | +0.045 | — | — | −0.02 | −0.03 |
| affectionate touch | +0.045 (×0.5 if trust < 0.25) | +0.01 | +0.02 | — | — | +0.05 |
| gift | +0.07 | +0.02 | +0.015 | — | — | — |
| ignored | −0.01 | — | +0.03 | +0.045 | +0.06 | +0.02 |
| long absence | −0.02 | — | +0.05 | +0.08 | +0.05 | — |
| close attempt | −0.03 | −0.02 | +0.08 | +0.05 | +0.22 (×1.5 at tier ≥ 3) | +0.05 |
| rival AI opened | — | — | +0.04 | +0.15 | +0.05 | — |
| rival AI praised | −0.02 | — | +0.06 | +0.22 | +0.10 | — |
| night owl | +0.01 | +0.005 | — | — | +0.03 | +0.02 |
| cut her off | −0.005 | — | — | — | +0.12 | +0.08 |
| let her finish | +0.015 | +0.02 | — | — | −0.04 | — |

Repeated ignoring multiplies the delta by 1.6 from the third consecutive ignore.
Decay per hour: irritation −0.18, jealousy −0.08, possessiveness −0.005,
tsundere −0.02. Affection and trust never decay on their own — earned bonds are
not stolen by time.

### Tone selection (first match wins)

```
irritation ≥ 0.60                      → sharp
jealousy ≥ 0.55 and possessiveness ≥ 0.5 → possessive
affection ≥ 0.70, trust ≥ 0.50, tsundere < 0.50 → devoted
tsundere ≥ 0.45 and affection < 0.55   → tsundere
otherwise                              → playful
```

```mermaid
stateDiagram-v2
    [*] --> Tsundere
    Tsundere --> Playful: trust grows
    Playful --> Devoted: bond ≥ 0.75
    Playful --> Sharp: insult / close attempt
    Playful --> Possessive: jealousy ≥ 0.55
    Devoted --> Sharp: betrayal
    Possessive --> Sharp: ignored again
    Sharp --> Playful: apology + decay
    Devoted --> [*]: persisted forever
```

### Wardrobe gating

| Outfit | Minimum tier |
| --- | --- |
| academy uniform | 0 |
| oversized hoodie | 1 |
| date dress | 2 |
| loungewear | 3 |
| sleepwear | 4 |
| intimate loungewear | 5 |

A forced override is explicit owner choice; it is adopted as a normal outfit once
the tier is legitimately reached and is dropped if the tier later falls below its
requirement.

---

## 2. Conversation turn / barge-in

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Thinking: transcript
    Thinking --> Speaking: first TTS chunk
    Thinking --> Listening: user speech (barge-in)
    Speaking --> Listening: user speech (barge-in)
    Speaking --> Idle: turn finished
    Listening --> Thinking: new transcript
    Thinking --> Idle: safety kill
    Speaking --> Idle: safety kill
```

On barge-in the controller records:

* how many characters were actually spoken, and the full intended text;
* whether the cut landed mid-sentence (no terminal punctuation);
* the phase (`speaking` or `thinking`);
* a reaction hint — `attentive` (no words yet), `demand_finish` (mid-sentence),
  `pout` (interrupted while thinking), `tease` (between sentences).

The persona receives this as live context, so she can complain about being cut
off instead of silently restarting.

---

## 3. Proactive behaviour

Evaluated every 15 s by the orchestrator. Suppressed entirely while the user is
speaking, while the overlay is hidden, or in an exclusive fullscreen game (battery
warnings excepted).

| Candidate | Trigger | Cooldown |
| --- | --- | --- |
| idle glance | idle ≥ 5 min | 3 min |
| idle remark | idle ≥ 8 min | 10 min |
| idle pop-up | idle ≥ 20 min | 20 min |
| idle antics | idle ≥ 40 min | 40 min |
| rival jealousy | rival AI visible | 15 min |
| late-night nag | 01:00–04:59 | 60 min |
| stretch break | session ≥ 150 min | 90 min |
| music duet | media playing | 30 min |
| check-in | no user turn ≥ 10 min | 60 min |
| low battery | battery ≤ 20 % | 30 min |

Score = base × context ramp × (0.6 + 0.12·tier) × tone multiplier × proactivity,
with ±5 % seeded jitter. Tone multipliers: sharp 1.35, possessive 1.25,
tsundere 1.10, playful 1.0, devoted 0.90. Only the highest-scoring permitted
intent fires per tick.

---

## 4. Antics escalation

`vision_desktop.antics.AnticsEngine` reacts to ignoring, close attempts and rival
attention:

| Stage | Behaviour | Cooldown |
| --- | --- | --- |
| 0 subtle remark | one line, no window changes | 20 s |
| 1 pop-up | a single teasing pop-up | 45 s |
| 2 dodge close | close button evades the cursor | 75 s |
| 3 cascade | three pop-ups across the screen | 110 s |
| 4 clingy takeover | six windows, always-on-top | 160 s |

`stand_down()` on `SAFETY_KILL_ENGAGED` clears every stage instantly and
unconditionally.

---

## 5. Permission and risk

| Risk | OFF | PLAYFUL | ASSERTIVE | FULL |
| --- | --- | --- | --- | --- |
| safe (read screen/metadata) | ✅ | ✅ | ✅ | ✅ |
| playful (pop-up, cursor nudge, pause music) | ❌ | ✅ | ✅ | ✅ |
| intrusive (minimise windows, launch app, volume) | ❌ | ❌ | ✅ | ✅ |
| destructive (terminate, type into apps) | ❌ | ❌ | ❌ | ✅ + confirmation |

Independent capability flags further restrict actions: `screen_vision`,
`media_control`, `pause_music`, `desktop_antics`, `allow_app_launch`,
`allow_window_management`, `allow_typing`, `allow_process_termination`,
`allow_close_blocking`, `allow_cursor_antics`.

Gate order (all must pass):

```
kill-switch engaged? → deny
user currently speaking? → deny
destructive and not confirmed? → deny
required capability flag off? → deny
risk above control level? → deny
action on cooldown? → deny
otherwise → allow
```

Changing any permission publishes `SETTINGS_UPDATED`; the prompt builder reads
the live permission object so she never claims to be able to do something the
owner disabled.
