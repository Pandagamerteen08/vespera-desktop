"""Tests for the wake-word gate — pure text logic, no audio and no models."""

from __future__ import annotations

import time

import pytest

from voice.wakeword import (
    DEFAULT_PHRASES,
    WakeWordGate,
    damerau_levenshtein,
    normalize,
)


@pytest.fixture
def gate() -> WakeWordGate:
    return WakeWordGate()


def test_exact_hit_strips_the_phrase(gate: WakeWordGate) -> None:
    result = gate.check("Vespera, what time is it?")

    assert result.triggered is True
    assert result.command == "what time is it?"
    assert result.matched_phrase == "vespera"
    assert result.distance == 0
    assert result.confidence == 1.0


@pytest.mark.parametrize(
    ("transcript", "expected"),
    [
        ("Vespera: hello there", "hello there"),
        ("VESPERA... are you awake", "are you awake"),
        ("'Vespera' — open the window", "open the window"),
        ("vespera,", ""),
        ("Vespera?", ""),
    ],
)
def test_punctuation_and_case_variants(gate: WakeWordGate, transcript: str, expected: str) -> None:
    result = gate.check(transcript)

    assert result.triggered is True
    assert result.command == expected


def test_multi_word_phrase(gate: WakeWordGate) -> None:
    result = gate.check("Hey Vespera, play something quiet")

    assert result.triggered is True
    assert result.matched_phrase == "hey vespera"
    assert result.command == "play something quiet"


@pytest.mark.parametrize("transcript", ["Vesperra, you there?", "Vespera, you there?"])
def test_fuzzy_spelling_of_the_name(gate: WakeWordGate, transcript: str) -> None:
    result = gate.check(transcript)

    assert result.triggered is True
    assert result.distance <= 1
    assert result.command == "you there?"


def test_fuzzy_accepts_a_two_edit_misspelling(gate: WakeWordGate) -> None:
    result = gate.check("Vespa, hello")

    assert result.triggered is True
    assert result.distance == 2
    assert result.command == "hello"


def test_fuzzy_handles_a_split_word(gate: WakeWordGate) -> None:
    result = gate.check("hey vesper a what's up")

    assert result.triggered is True
    assert result.matched_phrase == "hey vespera"
    assert result.command == "what's up"


@pytest.mark.parametrize(
    "transcript",
    [
        "I told Vespera about it yesterday",
        "so vespera can you hear me",
        "the vespera project is interesting",
    ],
)
def test_phrase_that_is_not_at_the_start_is_ignored(gate: WakeWordGate, transcript: str) -> None:
    assert gate.check(transcript).triggered is False


@pytest.mark.parametrize("transcript", ["", "   ", "\n\t ", "🙂🙂🙂", "…"])
def test_no_words_means_no_command(gate: WakeWordGate, transcript: str) -> None:
    result = gate.check(transcript)

    assert result.triggered is False
    assert result.command == ""
    assert result.confidence == 0.0


def test_japanese_transcript_keeps_its_text() -> None:
    gate = WakeWordGate(phrases=("ヴェスパ",))

    result = gate.check("ヴェスパ、今日は何曜日？")

    assert result.triggered is True
    assert result.command == "今日は何曜日？"


def test_custom_phrases_replace_the_defaults() -> None:
    gate = WakeWordGate(phrases=("computer", "hey computer"))

    assert gate.check("Computer, lights off").triggered is True
    assert gate.check("Vespera, lights off").triggered is False
    assert gate.phrases == ("computer", "hey computer")


def test_max_distance_zero_requires_an_exact_hit() -> None:
    gate = WakeWordGate(max_distance=0)

    assert gate.check("Vesperra, hello").triggered is False
    assert gate.check("Vespera, hello").triggered is True


def test_disabled_gate_passes_everything_through() -> None:
    gate = WakeWordGate(require_phrase=False)

    result = gate.check("just thinking out loud")

    assert result.triggered is True
    assert result.command == "just thinking out loud"
    assert result.matched_phrase is None
    assert result.confidence == 1.0
    assert gate.enabled is False


def test_min_command_chars_drops_noise_but_keeps_the_trigger() -> None:
    gate = WakeWordGate(min_command_chars=4)

    short = gate.check("Vespera ok")
    long = gate.check("Vespera open the window")

    assert short.triggered is True
    assert short.command == ""
    assert long.command == "open the window"


def test_enabled_reflects_configuration() -> None:
    assert WakeWordGate().enabled is True
    assert WakeWordGate(phrases=()).enabled is False
    assert WakeWordGate(require_phrase=False).enabled is False


def test_gate_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError):
        WakeWordGate(max_distance=-1)
    with pytest.raises(ValueError):
        WakeWordGate(min_command_chars=-1)


def test_confidence_decays_with_distance(gate: WakeWordGate) -> None:
    exact = gate.check("Vespera, go").confidence
    one = gate.check("Vesperra, go").confidence
    two = gate.check("Vespa, go").confidence

    assert exact == 1.0
    assert exact > one > two > 0.0


def test_very_long_transcript_is_bounded(gate: WakeWordGate) -> None:
    transcript = "Vespera " + ("filler words " * 900)

    started = time.perf_counter()
    result = gate.check(transcript)
    elapsed = time.perf_counter() - started

    assert result.triggered is True
    assert result.command.startswith("filler")
    assert elapsed < 0.5


def test_payload_shape(gate: WakeWordGate) -> None:
    payload = gate.check("Vespera, hi").as_payload()

    assert set(payload) == {"triggered", "command", "matched_phrase", "confidence", "distance"}
    assert payload["triggered"] is True
    assert payload["command"] == "hi"
    assert payload["distance"] == 0


def test_results_are_deterministic() -> None:
    gate = WakeWordGate()
    transcript = "Hey Vesperra, remind me to stretch"

    assert gate.check(transcript) == gate.check(transcript)


def test_normalize_flattens_case_and_punctuation() -> None:
    assert normalize("VESPERA,  hey!") == "vespera hey"
    assert normalize("") == ""


def test_damerau_levenshtein_counts_a_transposition_as_one() -> None:
    assert damerau_levenshtein("ca", "ac") == 1
    assert damerau_levenshtein("vespera", "vespera") == 0
    assert damerau_levenshtein("", "abc") == 3


def test_default_phrases_are_available() -> None:
    assert "vespera" in DEFAULT_PHRASES
    assert WakeWordGate().check("Okay Vespera, stop").triggered is True
