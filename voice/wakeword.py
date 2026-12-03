"""Wake-word gating for an always-open microphone.

Vespera keeps a microphone open, which means every sentence in the room reaches the
speech recogniser. The gate answers one question per transcript: *was that addressed
to her?* — and, when it was, it removes the phrase so the rest of the pipeline sees
only the command.

Design
------
* **Normalise, then match.** Text is NFKC-normalised and case-folded per character,
  then split into tokens on anything that is not a letter, a number or a combining
  mark. That keeps Japanese and Chinese intact (they have no spaces) while making
  ``"Vespera,"`` and ``"VESPERA"`` the same token.
* **Position matters.** A phrase only counts at the *start* of the utterance. This
  is what stops "I told Vespera about it" from becoming a command. A phrase buried in
  the middle of a sentence is deliberately ignored: the alternative is a gate that
  fires on every mention, and a companion who interrupts you to agree with herself.
* **Edit distance, not equality.** Speech-to-text mangles proper nouns ("vesperra",
  "vespa", "hey vesper a"), so the head of the utterance is compared with the phrase
  using a real Damerau-Levenshtein distance (adjacent transpositions cost one). The
  first ``n`` or ``n + 1`` tokens are tried, and the last two are also tried merged,
  which is how ``"hey vesper a"`` still matches ``"hey vespera"``.
* **Forgiveness is bounded.** ``max_distance`` defaults to 2; ``0`` disables
  fuzziness entirely; a phrase shorter than three characters never matches fuzzily.
  Confidence decays with distance and is also lower for shorter phrases, so callers
  can require a threshold instead of trusting a boolean.

Limits, stated plainly
----------------------
* Matching is **prefix-only**. "Vespera, what time is it?" works; "So, Vespera, what
  time is it?" does not.
* It is **orthographic**, not phonetic. A recogniser that writes "Wespera" is one
  edit away and matches; one that writes "Vesperha" is two and still matches; a
  homophone spelled completely differently will not.
* There is no speaker verification and no diarisation. Anyone in the room who says
  her name is talking to her, and the gate cannot tell them apart.
* It is pure: no I/O, no clocks, no randomness, no model. Given the same transcript
  and configuration it returns the same result, which is what makes it testable.

Disabled mode
-------------
``require_phrase=False`` turns the gate into a pass-through: every utterance is a
command, ``matched_phrase`` is ``None`` and confidence is ``1.0``. That is the
"always listening" setting, and it is the caller's job to make that trade explicit
to the user.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = [
    "DEFAULT_PHRASES",
    "WakeResult",
    "WakeWordGate",
    "damerau_levenshtein",
    "normalize",
]

#: Phrases accepted by default. Multi-word phrases are matched as whole units.
DEFAULT_PHRASES: tuple[str, ...] = ("vespera", "hey vespera", "okay vespera")

#: How many leading tokens are inspected. Bounded work on a pathological transcript.
_MAX_SCAN_TOKENS = 6

#: Phrases shorter than this must match exactly — fuzzy matching on two characters
#: would trigger on half the language.
_MIN_FUZZY_CHARS = 3

#: Characters trimmed from the edges of a command ("Vespera, ..." -> "...").
_EDGE_CHARS = " \t\r\n\"'“”‘’`´.,!?;:—–-…()[]{}<>«»、。！？，；：·"


@dataclass(frozen=True, slots=True)
class _Token:
    """One folded token plus the span it came from in the original text."""

    folded: str
    start: int
    end: int


def _fold_char(char: str) -> str:
    """NFKC-normalise and case-fold a single character."""

    return unicodedata.normalize("NFKC", char).casefold()


def _is_word(char: str) -> bool:
    """True for letters, digits and combining marks — the things a word is made of."""

    category = unicodedata.category(char)
    return category[0] in {"L", "N"} or category == "Mn"


def _tokenize(text: str, *, limit: int = _MAX_SCAN_TOKENS) -> list[_Token]:
    """Split ``text`` into folded tokens, keeping original offsets.

    ``limit`` bounds the work: the gate only ever looks at the head of an utterance,
    so a ten-thousand-character transcript costs the same as a short one.
    """

    tokens: list[_Token] = []
    start = -1
    buffer: list[str] = []

    for index, char in enumerate(text):
        if _is_word(char):
            if start < 0:
                start = index
            buffer.append(_fold_char(char))
            continue
        if start >= 0:
            tokens.append(_Token("".join(buffer), start, index))
            start = -1
            buffer = []
            if len(tokens) >= limit:
                return tokens

    if start >= 0:
        tokens.append(_Token("".join(buffer), start, len(text)))
    return tokens


def _strip_edges(text: str) -> str:
    """Trim whitespace and punctuation from both ends."""

    return text.strip(_EDGE_CHARS)


def _trim_command(text: str) -> str:
    """Trim the punctuation that separated the phrase, but keep the command's own.

    ``"Vespera, what time is it?"`` must yield ``"what time is it?"`` — the question
    mark is part of the command, the comma was part of the address.
    """

    return text.lstrip(_EDGE_CHARS).rstrip()


def damerau_levenshtein(left: str, right: str) -> int:
    """Optimal-string-alignment distance: insert, delete, substitute, transpose.

    Two rolling rows are enough for the whole table, so memory is proportional to
    the shorter side and the function is safe to call per utterance.
    """

    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)

    previous_previous: list[int] | None = None
    previous = list(range(len(right) + 1))

    for i, left_char in enumerate(left, start=1):
        current = [i]
        for j, right_char in enumerate(right, start=1):
            cost = 0 if left_char == right_char else 1
            value = min(
                current[j - 1] + 1,
                previous[j] + 1,
                previous[j - 1] + cost,
            )
            if (
                previous_previous is not None
                and i > 1
                and j > 1
                and left_char == right[j - 2]
                and left[i - 2] == right_char
            ):
                value = min(value, previous_previous[j - 2] + 1)
            current.append(value)
        previous_previous, previous = previous, current

    return previous[-1]


@dataclass(frozen=True, slots=True)
class WakeResult:
    """Outcome of one gate check."""

    triggered: bool
    command: str
    matched_phrase: str | None
    confidence: float
    distance: int

    def as_payload(self) -> dict[str, object]:
        """JSON-friendly form for the bus and the diagnostics overlay."""

        return {
            "triggered": self.triggered,
            "command": self.command,
            "matched_phrase": self.matched_phrase,
            "confidence": round(self.confidence, 3),
            "distance": self.distance,
        }


class WakeWordGate:
    """Decide whether a transcript is addressed to Vespera, and strip the phrase."""

    def __init__(
        self,
        phrases: Sequence[str] = DEFAULT_PHRASES,
        *,
        max_distance: int = 2,
        require_phrase: bool = True,
        min_command_chars: int = 1,
    ) -> None:
        if max_distance < 0:
            raise ValueError("max_distance must be zero or greater")
        if min_command_chars < 0:
            raise ValueError("min_command_chars must be zero or greater")

        compiled: list[tuple[str, int]] = []
        seen: set[tuple[str, ...]] = set()
        for phrase in phrases:
            words = tuple(token.folded for token in _tokenize(phrase))
            if not words or words in seen:
                continue
            seen.add(words)
            compiled.append((" ".join(words), len(words)))

        self._phrases: tuple[tuple[str, int], ...] = tuple(compiled)
        self._max_distance = int(max_distance)
        self._require_phrase = bool(require_phrase)
        self._min_command_chars = int(min_command_chars)

    @property
    def enabled(self) -> bool:
        """True when the gate actually filters transcripts."""

        return self._require_phrase and bool(self._phrases)

    @property
    def phrases(self) -> tuple[str, ...]:
        """The normalised phrases this gate accepts, in configuration order."""

        return tuple(phrase for phrase, _ in self._phrases)

    def check(self, transcript: str) -> WakeResult:
        """Return whether ``transcript`` addresses her, and the command inside it."""

        text = transcript or ""

        if not self._require_phrase:
            return WakeResult(
                triggered=True,
                command=_strip_edges(text),
                matched_phrase=None,
                confidence=1.0,
                distance=0,
            )

        tokens = _tokenize(text)
        if not tokens:
            return WakeResult(False, "", None, 0.0, 0)

        best_key: tuple[int, int] | None = None
        best_end = 0
        best_phrase = ""
        best_distance = 0

        for phrase, word_count in self._phrases:
            if len(tokens) < word_count:
                continue

            phrase_words = phrase.split(" ")
            local_key: tuple[int, int] | None = None
            local_end = 0
            local_distance = 0
            for consumed in (word_count, word_count + 1):
                if consumed > len(tokens):
                    break
                window = [token.folded for token in tokens[:consumed]]
                alignments = [window]
                # A recogniser splits a proper noun now and then ("vesper a"), so a
                # short trailing fragment may be glued onto the previous token. The
                # merge is deliberately narrow: it only applies to a fragment of at
                # most three characters, otherwise "so vespera" would collapse into
                # a two-edit match for "vespera".
                if consumed >= 2 and len(window[-1]) <= 3 < len(window[-2]):
                    alignments.append([*window[:-2], window[-2] + window[-1]])
                for words in alignments:
                    if len(words) != len(phrase_words):
                        continue
                    distances = [
                        damerau_levenshtein(word, target)
                        for word, target in zip(words, phrase_words, strict=True)
                    ]
                    total = sum(distances)
                    # The distinctive word (the name) gets the full budget; the filler
                    # in front of it ("hey", "okay") gets one edit, so "the vespera"
                    # cannot pass itself off as "hey vespera".
                    if distances[-1] > self._max_distance or total > self._max_distance:
                        continue
                    if any(distance > min(self._max_distance, 1) for distance in distances[:-1]):
                        continue
                    if total and len(phrase.replace(" ", "")) < _MIN_FUZZY_CHARS:
                        continue
                    key = (total, -consumed)
                    if local_key is None or key < local_key:
                        local_key = key
                        local_end = tokens[consumed - 1].end
                        local_distance = total

            if local_key is None:
                continue
            if best_key is None or local_key < best_key:
                best_key = local_key
                best_end = local_end
                best_phrase = phrase
                best_distance = local_distance

        if best_key is None:
            return WakeResult(False, _strip_edges(text), None, 0.0, 0)

        command = _trim_command(text[best_end:])
        if len(command) < self._min_command_chars:
            command = ""

        char_count = len(best_phrase.replace(" ", ""))
        confidence = 1.0
        if best_distance:
            confidence = max(0.0, 1.0 - best_distance / (char_count + 1))

        return WakeResult(
            triggered=True,
            command=command,
            matched_phrase=best_phrase,
            confidence=round(confidence, 3),
            distance=best_distance,
        )


def normalize(text: str) -> str:
    """The comparison form of ``text``: folded tokens joined by single spaces.

    Exposed because it is the only way to reason about why a gate did or did not
    fire — and because the diagnostics view shows it verbatim.
    """

    return " ".join(token.folded for token in _tokenize(text, limit=10_000))
