"""Tests for the voice activation state machine."""

from __future__ import annotations

import json

import pytest

from voice.activation import ActivationState, ActivationUpdate, VoiceActivationFlow


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def flow(**kwargs: float) -> tuple[VoiceActivationFlow, FakeClock]:
    clock = FakeClock()
    return VoiceActivationFlow(clock=clock, **kwargs), clock


# ---------------------------------------------------------------------------
# resting state
# ---------------------------------------------------------------------------
def test_starts_idle() -> None:
    machine, _clock = flow()
    assert machine.state is ActivationState.IDLE


def test_tick_while_idle_is_a_no_op() -> None:
    machine, clock = flow()
    clock.tick(30)
    update = machine.tick()
    assert update.state is ActivationState.IDLE
    assert update.reason == "idle"
    assert update.window_remaining_s == 0.0
    assert machine.state is ActivationState.IDLE


def test_empty_transcript_while_idle_stays_idle() -> None:
    machine, _clock = flow()
    update = machine.on_transcript("   ")
    assert update.state is ActivationState.IDLE
    assert update.reason == "empty"
    assert machine.state is ActivationState.IDLE


def test_direct_transcript_while_idle_is_a_command() -> None:
    machine, _clock = flow()
    update = machine.on_transcript("turn the music down")
    assert update.state is ActivationState.COMMAND
    assert update.command == "turn the music down"
    assert update.reason == "direct"
    # COMMAND is transient: the flow is already back at rest.
    assert machine.state is ActivationState.IDLE


# ---------------------------------------------------------------------------
# arming and listening
# ---------------------------------------------------------------------------
def test_speech_start_while_idle_arms_the_window() -> None:
    machine, _clock = flow()
    update = machine.on_speech_start()
    assert update.state is ActivationState.ARMED
    assert machine.state is ActivationState.ARMED
    assert update.window_remaining_s == pytest.approx(6.0)


def test_speech_start_while_armed_starts_listening() -> None:
    machine, _clock = flow()
    machine.on_speech_start()
    update = machine.on_speech_start()
    assert update.state is ActivationState.LISTENING
    assert machine.state is ActivationState.LISTENING


def test_transcript_while_armed_moves_to_listening_without_emitting() -> None:
    machine, _clock = flow()
    machine.on_speech_start()
    update = machine.on_transcript("vespera")
    assert update.state is ActivationState.LISTENING
    assert update.command == ""
    assert update.reason == "heard"
    assert machine.state is ActivationState.LISTENING


def test_empty_transcript_while_armed_keeps_arming() -> None:
    machine, _clock = flow()
    machine.on_speech_start()
    update = machine.on_transcript("")
    assert update.state is ActivationState.ARMED
    assert update.reason == "empty"


def test_empty_transcript_while_listening_keeps_listening() -> None:
    machine, _clock = flow()
    machine.on_speech_start()
    machine.on_speech_start()
    update = machine.on_transcript("  ")
    assert update.state is ActivationState.LISTENING
    assert machine.state is ActivationState.LISTENING


def test_speech_end_with_text_emits_the_command() -> None:
    machine, clock = flow()
    machine.on_speech_start()
    machine.on_transcript("what time is it")
    clock.tick(0.4)
    update = machine.on_speech_end()
    assert update.state is ActivationState.COMMAND
    assert update.command == "what time is it"
    assert update.reason == "end"
    assert machine.state is ActivationState.IDLE


def test_transcript_while_listening_completes_the_command() -> None:
    machine, _clock = flow()
    machine.on_speech_start()
    machine.on_transcript("hey")
    update = machine.on_transcript("set a timer")
    assert update.state is ActivationState.COMMAND
    assert update.command == "hey set a timer"
    assert machine.state is ActivationState.IDLE


def test_speech_end_without_text_starts_the_close_timer() -> None:
    machine, _clock = flow()
    machine.on_speech_start()
    machine.on_speech_start()
    update = machine.on_speech_end()
    assert update.state is ActivationState.LISTENING
    assert update.reason == "waiting"
    assert machine.state is ActivationState.LISTENING


def test_speech_end_while_idle_is_ignored() -> None:
    machine, _clock = flow()
    update = machine.on_speech_end()
    assert update.state is ActivationState.IDLE
    assert update.reason == "ignored"
    assert machine.state is ActivationState.IDLE


# ---------------------------------------------------------------------------
# expiry
# ---------------------------------------------------------------------------
def test_armed_window_expires_without_speech() -> None:
    machine, clock = flow(open_window_s=5.0)
    machine.on_speech_start()
    clock.tick(5.0)
    update = machine.tick()
    assert update.state is ActivationState.TIMEOUT
    assert update.reason == "window_expired"
    assert machine.state is ActivationState.IDLE


def test_armed_window_survives_inside_the_deadline() -> None:
    machine, clock = flow(open_window_s=5.0)
    machine.on_speech_start()
    clock.tick(4.9)
    assert machine.tick().state is ActivationState.ARMED


def test_partial_speech_times_out_after_the_close_window() -> None:
    machine, clock = flow(close_silence_s=1.0)
    machine.on_speech_start()
    machine.on_speech_start()
    clock.tick(0.5)
    machine.on_speech_end()
    clock.tick(1.0)
    update = machine.tick()
    assert update.state is ActivationState.TIMEOUT
    assert update.reason == "silence"


def test_transcript_inside_the_close_window_still_completes() -> None:
    machine, clock = flow(close_silence_s=1.0)
    machine.on_speech_start()
    machine.on_speech_start()
    clock.tick(0.5)
    machine.on_speech_end()
    clock.tick(0.7)
    update = machine.on_transcript("open the notes")
    assert update.state is ActivationState.COMMAND
    assert update.command == "open the notes"


def test_max_utterance_forces_a_command_when_text_was_heard() -> None:
    machine, clock = flow(max_utterance_s=10.0)
    machine.on_speech_start()
    machine.on_transcript("long rambling")
    clock.tick(10.0)
    update = machine.tick()
    assert update.state is ActivationState.COMMAND
    assert update.command == "long rambling"
    assert update.reason == "max_utterance"


def test_max_utterance_times_out_when_nothing_was_heard() -> None:
    machine, clock = flow(max_utterance_s=10.0)
    machine.on_speech_start()
    machine.on_speech_start()
    clock.tick(10.0)
    update = machine.tick()
    assert update.state is ActivationState.TIMEOUT
    assert update.reason == "max_utterance"


# ---------------------------------------------------------------------------
# length, remaining time, reset
# ---------------------------------------------------------------------------
def test_short_command_is_dropped() -> None:
    machine, _clock = flow(min_command_chars=3)
    update = machine.on_transcript("ok")
    assert update.state is ActivationState.IDLE
    assert update.reason == "too_short"
    assert update.command == ""
    assert machine.state is ActivationState.IDLE


def test_short_command_does_not_block_the_next_one() -> None:
    machine, _clock = flow(min_command_chars=3)
    machine.on_transcript("ok")
    update = machine.on_transcript("open the window")
    assert update.state is ActivationState.COMMAND
    assert update.command == "open the window"


def test_window_remaining_decreases_while_armed() -> None:
    machine, clock = flow(open_window_s=6.0)
    machine.on_speech_start()
    assert machine.tick().window_remaining_s == pytest.approx(6.0)
    clock.tick(2.0)
    assert machine.tick().window_remaining_s == pytest.approx(4.0)


def test_window_remaining_is_zero_at_rest() -> None:
    machine, _clock = flow()
    update = machine.on_transcript("hello there")
    assert update.window_remaining_s == 0.0


def test_reset_abandons_the_window() -> None:
    machine, _clock = flow()
    machine.on_speech_start()
    machine.on_transcript("half a command")
    update = machine.reset()
    assert update.state is ActivationState.IDLE
    assert update.reason == "reset"
    assert machine.state is ActivationState.IDLE
    assert machine.tick().state is ActivationState.IDLE


def test_speech_after_a_command_arms_a_new_window() -> None:
    machine, _clock = flow()
    machine.on_transcript("first command")
    update = machine.on_speech_start()
    assert update.state is ActivationState.ARMED
    assert machine.state is ActivationState.ARMED


# ---------------------------------------------------------------------------
# contract
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "kwargs",
    [
        {"open_window_s": 0.0},
        {"open_window_s": -1.0},
        {"close_silence_s": 0.0},
        {"max_utterance_s": 0.0},
        {"min_command_chars": -1},
    ],
)
def test_invalid_configuration_is_rejected(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        VoiceActivationFlow(**kwargs)


def test_update_payload_is_json_safe() -> None:
    update = ActivationUpdate(ActivationState.LISTENING, "", "waiting", 3.4567)
    payload = update.as_payload()
    assert json.loads(json.dumps(payload)) == {
        "state": "listening",
        "command": "",
        "reason": "waiting",
        "window_remaining_s": 3.457,
    }


def test_full_natural_sequence() -> None:
    machine, clock = flow(open_window_s=6.0, close_silence_s=1.0, max_utterance_s=15.0)

    assert machine.on_speech_start().state is ActivationState.ARMED
    clock.tick(0.6)
    assert machine.on_speech_end().reason == "ignored"  # nothing was being listened to yet
    clock.tick(0.2)
    assert machine.on_speech_start().state is ActivationState.LISTENING
    clock.tick(0.3)
    completed = machine.on_transcript("hey vespera, dim the lights")
    assert completed.state is ActivationState.COMMAND
    assert completed.command == "hey vespera, dim the lights"
    assert machine.state is ActivationState.IDLE
    assert machine.tick().state is ActivationState.IDLE


def test_determinism_for_identical_sequences() -> None:
    def run() -> list[tuple[str, str]]:
        machine, clock = flow()
        out = [(machine.on_speech_start().state, "")]
        clock.tick(0.5)
        out.append((machine.on_transcript("do the thing").state, ""))
        clock.tick(2.0)
        out.append((machine.tick().state, ""))
        return out

    assert run() == run()
