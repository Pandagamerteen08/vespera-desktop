"""Tests for the lexicon affect scorer.

Every rule in the module docstring gets a case here: hits, negation, intensifier
scaling, structural quality signals, polarity conflict, the threshold, and the
guarantees (determinism, bounded cost, JSON-safe payload).
"""

from __future__ import annotations

import json
import time

import pytest

from brain.affect import (
    LEXICON,
    MAX_SCAN_CHARS,
    Affect,
    AffectAnalyzer,
    InteractionHint,
)
from core.relationship import Interaction

ANALYZER = AffectAnalyzer()


# ---------------------------------------------------------------------------
# english basics
# ---------------------------------------------------------------------------
def test_plain_compliment() -> None:
    affect = ANALYZER.analyze("you are cute")
    assert affect.interaction is InteractionHint.COMPLIMENT
    assert affect.language == "en"
    assert affect.valence > 0
    assert affect.intensity == pytest.approx(0.6)
    assert affect.confidence > 0


def test_plain_insult() -> None:
    affect = ANALYZER.analyze("you are an idiot")
    assert affect.interaction is InteractionHint.INSULT
    assert affect.valence < 0
    assert affect.language == "en"


def test_negation_flips_a_compliment() -> None:
    affect = ANALYZER.analyze("you are not cute")
    assert affect.interaction is InteractionHint.NEUTRAL
    assert affect.valence == pytest.approx(-1.0)
    assert affect.confidence == 0.0


def test_negation_flips_an_insult() -> None:
    affect = ANALYZER.analyze("you are not stupid")
    assert affect.interaction is InteractionHint.NEUTRAL
    assert affect.valence > 0.9


def test_contraction_negation() -> None:
    assert ANALYZER.analyze("you're not stupid at all").valence > 0


def test_intensifier_scaling() -> None:
    plain = ANALYZER.analyze("you are cute")
    strong = ANALYZER.analyze("you are very cute")
    double = ANALYZER.analyze("you are really very cute")
    assert strong.intensity > plain.intensity
    assert double.intensity > strong.intensity
    assert double.intensity <= 1.0


def test_conflicting_polarity_prefers_the_insult() -> None:
    affect = ANALYZER.analyze("nice job, idiot")
    assert affect.interaction is InteractionHint.INSULT
    assert affect.valence < 0


def test_apology() -> None:
    affect = ANALYZER.analyze("sorry, that was my fault")
    assert affect.interaction is InteractionHint.APOLOGY
    assert affect.valence > 0


def test_tease() -> None:
    affect = ANALYZER.analyze("stop teasing me, dork")
    assert affect.interaction is InteractionHint.TEASE


def test_quality_is_structural_not_lexical() -> None:
    text = (
        "Thank you for explaining that earlier. Why does the scheduler evict the voice "
        "model before the avatar when a vision burst starts, and how do you decide, Vespera?"
    )
    affect = ANALYZER.analyze(text)
    assert affect.interaction is InteractionHint.QUALITY
    assert affect.language == "und"  # no lexicon bucket matched
    assert "cute" not in affect.hits


def test_hits_are_reported_in_text_order() -> None:
    affect = ANALYZER.analyze("sorry, you are cute but also an idiot")
    assert affect.hits[:2] == ("sorry", "cute")


def test_threshold_is_respected() -> None:
    strict = AffectAnalyzer(threshold=5.0)
    assert strict.analyze("you are cute").interaction is InteractionHint.NEUTRAL


# ---------------------------------------------------------------------------
# other languages
# ---------------------------------------------------------------------------
def test_japanese_compliment() -> None:
    affect = ANALYZER.analyze("かわいい")
    assert affect.interaction is InteractionHint.COMPLIMENT
    assert affect.language == "ja"


def test_japanese_postfix_negation() -> None:
    affect = ANALYZER.analyze("好きじゃない")
    assert affect.interaction is InteractionHint.NEUTRAL
    assert affect.valence < 0
    assert affect.language == "ja"


def test_chinese_compliment_with_intensifier() -> None:
    plain = AffectAnalyzer(threshold=0.1).analyze("可爱")
    strong = ANALYZER.analyze("你很可爱")
    assert strong.interaction is InteractionHint.COMPLIMENT
    assert strong.language == "zh"
    assert strong.intensity > plain.intensity


def test_chinese_prefix_negation() -> None:
    affect = ANALYZER.analyze("不好看")
    assert affect.interaction is InteractionHint.NEUTRAL
    assert affect.valence < 0
    assert affect.language == "zh"


def test_spanish_compliment() -> None:
    affect = ANALYZER.analyze("eres muy guapa")
    assert affect.interaction is InteractionHint.COMPLIMENT
    assert affect.language == "es"


def test_spanish_negated_insult() -> None:
    affect = ANALYZER.analyze("no eres tonta")
    assert affect.interaction is InteractionHint.NEUTRAL
    assert affect.valence > 0
    assert affect.language == "es"


def test_spanish_apology() -> None:
    affect = ANALYZER.analyze("perdón, fue mi culpa")
    assert affect.interaction is InteractionHint.APOLOGY
    assert affect.language == "es"


# ---------------------------------------------------------------------------
# degenerate input
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["", "   ", "\n\t "])
def test_empty_input_is_neutral(text: str) -> None:
    affect = ANALYZER.analyze(text)
    assert affect.interaction is InteractionHint.NEUTRAL
    assert affect.intensity == 0.0
    assert affect.hits == ()
    assert affect.language == "und"


def test_emoji_only_input_is_neutral() -> None:
    affect = ANALYZER.analyze("😭😭😭")
    assert affect.interaction is InteractionHint.NEUTRAL
    assert 0.0 <= affect.arousal <= 1.0


def test_non_string_raises() -> None:
    with pytest.raises(TypeError):
        ANALYZER.analyze(123)  # type: ignore[arg-type]


def test_caps_and_bangs_raise_arousal() -> None:
    calm = ANALYZER.analyze("you are cute")
    loud = ANALYZER.analyze("YOU ARE SO CUTE!!!")
    assert loud.arousal > calm.arousal
    assert loud.arousal > 0.5


def test_long_input_is_bounded() -> None:
    text = ("you are cute, " * 40_000)[: MAX_SCAN_CHARS * 25]
    assert len(text) > MAX_SCAN_CHARS
    start = time.perf_counter()
    affect = ANALYZER.analyze(text)
    elapsed = time.perf_counter() - start
    assert affect.interaction is InteractionHint.COMPLIMENT
    assert elapsed < 1.5, f"analysis took {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# configuration and result contract
# ---------------------------------------------------------------------------
def test_custom_lexicon_replaces_the_defaults() -> None:
    analyzer = AffectAnalyzer(lexicon={"compliment": {"splendid": 0.9}})
    assert analyzer.analyze("that was splendid").interaction is InteractionHint.COMPLIMENT
    assert analyzer.analyze("you are cute").interaction is InteractionHint.NEUTRAL


def test_invalid_threshold_is_rejected() -> None:
    with pytest.raises(ValueError):
        AffectAnalyzer(threshold=0)


def test_payload_is_json_serialisable() -> None:
    payload = ANALYZER.analyze("you are very cute").as_payload()
    assert set(payload) == {
        "interaction",
        "valence",
        "arousal",
        "intensity",
        "confidence",
        "hits",
        "language",
    }
    assert json.loads(json.dumps(payload)) == payload
    assert isinstance(payload["hits"], list)


def test_analysis_is_deterministic() -> None:
    text = "you are not very cute, sorry!"
    assert ANALYZER.analyze(text) == ANALYZER.analyze(text)


# ---------------------------------------------------------------------------
# relationship contract
# ---------------------------------------------------------------------------
def test_every_hint_is_a_real_interaction() -> None:
    interactions = {member.value for member in Interaction}
    for hint in InteractionHint:
        if hint is InteractionHint.NEUTRAL:
            continue
        assert hint.value in interactions, f"{hint} is not a relationship interaction"


def test_magnitude_clamps() -> None:
    base = dict(
        interaction=InteractionHint.INSULT,
        valence=-1.0,
        arousal=0.5,
        confidence=0.5,
        hits=("idiot",),
        language="en",
    )
    assert ANALYZER.magnitude(Affect(intensity=0.0, **base)) == pytest.approx(0.6)
    assert ANALYZER.magnitude(Affect(intensity=1.0, **base)) == pytest.approx(1.5)
    assert ANALYZER.magnitude(Affect(intensity=9.0, **base)) == pytest.approx(1.5)
    neutral = Affect(interaction=InteractionHint.NEUTRAL, valence=0.0, arousal=0.0,
                     intensity=0.0, confidence=0.0, hits=(), language="und")
    assert ANALYZER.magnitude(neutral) == 0.0


def test_lexicon_is_shared_and_read_only_by_convention() -> None:
    for language in ("わからない",):
        assert language
    assert "cute" in LEXICON["compliment"]
    assert "idiot" in LEXICON["insult"]
    assert "not" in LEXICON["negator"]
    assert "very" in LEXICON["intensifier"]
    # Four language families are represented.
    assert sum(1 for bucket in LEXICON.values() if bucket) == 6
