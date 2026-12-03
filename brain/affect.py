"""Explainable affect scoring for one user utterance.

The companion must be able to *earn* a mood. Waiting for a keyword handler means
``apply(Interaction.COMPLIMENT)`` only ever fires when some caller guesses that a
sentence was a compliment — so this module reads the sentence instead and returns
the interaction it most resembles, plus the lexicon entries that made it decide.

It is deliberately not a neural model. It is a lexicon scorer with negation,
intensifier scaling and a few structural signals, which buys three properties a
small classifier would not:

* **Explainable** — :attr:`Affect.hits` names the terms that fired, so a wrong
  mood can be traced to a wrong entry rather than to an opaque weight.
* **Deterministic** — the same sentence always produces the same
  :class:`Affect`; no clock, no randomness, no I/O, no model file.
* **Bounded** — the cost is one pass over a capped slice of text, so a 50 KB
  paste cannot stall the event loop.

Scoring rules, in the order they are applied:

1. **Lexicon hits.** Every occurrence of a known term contributes its weight to
   its bucket. Multi-word terms (``"love you"``) match as n-grams; CJK terms are
   matched by substring and overlaps are resolved longest-first.
2. **Negation.** A negator within three preceding words (or, for Japanese, a
   negative suffix within five following characters) flips the contribution's
   sign. ``"not cute"`` therefore scores *against* the compliment bucket instead
   of being ignored, which is what makes the resulting valence negative.
3. **Intensifiers.** A preceding intensifier (within two words, or four CJK
   characters) multiplies the contribution by 1.5; two or more cap at 2.0.
4. **Structural signals.** ``QUALITY_CONVERSATION`` is not a word list: it fires
   on length (20+ words), a question addressed to her, thanks, or her own name
   being used, at 0.15 each, capped at 0.60.
5. **Polarity conflict.** When praise and an insult appear in the same sentence,
   the *peak* single weight decides rather than the totals, so
   ``"nice job, idiot"`` lands on ``INSULT``. The losing polarity is zeroed.
6. **Threshold.** A winner below ``threshold`` (default 0.25) is reported as
   ``NEUTRAL`` with zero confidence; its valence still reflects the text, so a
   mild "not cute" is not silently happy.

Known limits — say them out loud rather than pretending otherwise: sarcasm,
quoting, and negated insults ("you're not an idiot") are all hard; a single
weighted insult outweighs several compliments; and language detection is decided
by which lexicon matched, so a term shared by two languages reports the language
that was loaded first.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "LEXICON",
    "MAX_SCAN_CHARS",
    "TERM_LANGUAGE",
    "Affect",
    "AffectAnalyzer",
    "InteractionHint",
]

#: Text beyond this many characters is ignored. Utterances are short; this bound
#: exists so a pasted document cannot turn into a lexing hot spot.
MAX_SCAN_CHARS = 4000

_WORD_RE = re.compile(r"[a-z0-9]+(?:['\u2019][a-z]+)?")
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")

#: Buckets that add to valence, and the one that subtracts from it.
_POSITIVE = ("compliment", "tease", "quality")
_NEGATIVE = ("insult",)
_SOFT = ("apology",)
_SCORED = (*_POSITIVE, *_NEGATIVE, *_SOFT)

# ---------------------------------------------------------------------------
# lexicon, grouped by language so detection has something to count
# ---------------------------------------------------------------------------
_TERMS: Mapping[str, Mapping[str, Mapping[str, float]]] = {
    "en": {
        "compliment": {
            "cute": 0.60,
            "adorable": 0.60,
            "beautiful": 0.65,
            "pretty": 0.55,
            "amazing": 0.60,
            "great": 0.50,
            "love you": 0.80,
            "smart": 0.50,
            "kind": 0.50,
            "perfect": 0.65,
            "nice job": 0.50,
            "proud of you": 0.60,
            "good girl": 0.55,
        },
        "insult": {
            "idiot": 0.90,
            "stupid": 0.85,
            "dumb": 0.75,
            "useless": 0.80,
            "annoying": 0.70,
            "shut up": 0.80,
            "hate you": 0.95,
            "ugly": 0.80,
            "worthless": 0.90,
            "pathetic": 0.85,
        },
        "apology": {
            "sorry": 0.80,
            "apologise": 0.85,
            "apologize": 0.85,
            "my fault": 0.80,
            "forgive me": 0.85,
            "i was wrong": 0.75,
        },
        "tease": {
            "teasing": 0.50,
            "kidding": 0.45,
            "joking": 0.45,
            "dork": 0.50,
            "nerd": 0.45,
            "silly": 0.45,
            "cheeky": 0.45,
            "smug": 0.40,
        },
        "intensifier": {
            "very": 0.50,
            "really": 0.50,
            "so": 0.35,
            "extremely": 0.80,
            "super": 0.60,
            "totally": 0.60,
            "absolutely": 0.80,
        },
        "negator": {
            "not": 1.0,
            "never": 1.0,
            "dont": 1.0,
            "doesnt": 1.0,
            "isnt": 1.0,
            "arent": 1.0,
            "wasnt": 1.0,
            "cant": 1.0,
        },
    },
    "ja": {
        "compliment": {
            "かわいい": 0.65,
            "可愛い": 0.65,
            "きれい": 0.60,
            "綺麗": 0.60,
            "すごい": 0.55,
            "素敵": 0.60,
            "好き": 0.70,
            "愛してる": 0.85,
            "優しい": 0.55,
            "頭いい": 0.55,
        },
        "insult": {
            "ばか": 0.85,
            "バカ": 0.85,
            "馬鹿": 0.85,
            "嫌い": 0.80,
            "うるさい": 0.70,
            "うざい": 0.75,
            "最低": 0.80,
            "死ね": 0.95,
        },
        "apology": {
            "ごめん": 0.80,
            "ごめんなさい": 0.85,
            "申し訳": 0.85,
            "謝る": 0.70,
            "悪かった": 0.70,
        },
        "tease": {
            "からかう": 0.50,
            "冗談": 0.45,
            "意地悪": 0.50,
            "ツンデレ": 0.40,
        },
        "intensifier": {
            "とても": 0.70,
            "すごく": 0.70,
            "本当に": 0.70,
            "超": 0.60,
        },
        "negator": {
            "ない": 0.80,
            "じゃない": 0.90,
            "ではない": 0.90,
            "ません": 0.80,
        },
    },
    "zh": {
        "compliment": {
            "可爱": 0.65,
            "漂亮": 0.60,
            "好看": 0.60,
            "厉害": 0.55,
            "喜欢你": 0.70,
            "爱你": 0.85,
            "聪明": 0.55,
            "温柔": 0.55,
        },
        "insult": {
            "笨蛋": 0.80,
            "傻": 0.75,
            "讨厌": 0.80,
            "滚开": 0.85,
            "白痴": 0.90,
            "丑": 0.75,
            "烦人": 0.70,
        },
        "apology": {
            "对不起": 0.85,
            "抱歉": 0.80,
            "不好意思": 0.70,
            "我错了": 0.75,
        },
        "tease": {
            "开玩笑": 0.50,
            "逗你": 0.50,
            "调皮": 0.45,
        },
        "intensifier": {
            "很": 0.50,
            "非常": 0.75,
            "超级": 0.70,
            "真的": 0.60,
        },
        "negator": {
            "不": 0.80,
            "没": 0.80,
            "别": 0.80,
        },
    },
    "es": {
        "compliment": {
            "guapa": 0.60,
            "bonita": 0.60,
            "hermosa": 0.65,
            "increíble": 0.60,
            "te quiero": 0.80,
            "lista": 0.50,
            "amable": 0.55,
            "genial": 0.55,
        },
        "insult": {
            "idiota": 0.85,
            "tonta": 0.80,
            "estúpida": 0.85,
            "inútil": 0.80,
            "fea": 0.75,
            "cállate": 0.80,
            "odio": 0.90,
        },
        "apology": {
            "perdón": 0.80,
            "lo siento": 0.85,
            "disculpa": 0.80,
            "fue mi culpa": 0.80,
        },
        "tease": {
            "broma": 0.45,
            "bromeando": 0.45,
            "traviesa": 0.50,
            "pícara": 0.45,
        },
        "intensifier": {
            "muy": 0.60,
            "realmente": 0.60,
            "demasiado": 0.65,
        },
        "negator": {
            "no": 0.90,
            "nunca": 0.90,
            "nada": 0.70,
        },
    },
}


def _flatten() -> tuple[dict[str, dict[str, float]], dict[str, str]]:
    """Collapse the per-language source into bucket → term → weight, plus owners."""

    buckets: dict[str, dict[str, float]] = {}
    owners: dict[str, str] = {}
    for language, groups in _TERMS.items():
        for bucket, terms in groups.items():
            target = buckets.setdefault(bucket, {})
            for term, weight in terms.items():
                # First language wins a shared spelling (ja/zh share kanji).
                if term in owners:
                    continue
                target[term] = weight
                owners[term] = language
    return buckets, owners


#: ``bucket → term → weight``. Replace wholesale via ``AffectAnalyzer(lexicon=…)``;
#: a partial mapping disables every bucket it does not mention.
LEXICON: Mapping[str, Mapping[str, float]]
LEXICON, TERM_LANGUAGE = _flatten()


# ---------------------------------------------------------------------------
# result types
# ---------------------------------------------------------------------------
class InteractionHint(StrEnum):
    """The interaction an utterance most resembles.

    Every member except :attr:`NEUTRAL` is also a member of
    :class:`core.relationship.Interaction`, so a hint can be applied directly.
    """

    NEUTRAL = "neutral"
    COMPLIMENT = "compliment"
    TEASE = "tease_back"
    APOLOGY = "apology"
    INSULT = "insult"
    QUALITY = "quality_conversation"


#: Lexicon bucket → the hint it produces. ``tease`` is a bucket, ``tease_back``
#: is the relationship interaction, so the two cannot be mapped by name.
_BUCKET_HINT: Mapping[str, InteractionHint] = {
    "compliment": InteractionHint.COMPLIMENT,
    "tease": InteractionHint.TEASE,
    "apology": InteractionHint.APOLOGY,
    "insult": InteractionHint.INSULT,
    "quality": InteractionHint.QUALITY,
}

#: How a bucket's signed score moves valence. Praise adds, an insult subtracts
#: (so a *negated* insult — "not stupid" — adds), an apology adds a little.
_POLARITY: Mapping[str, float] = {
    "compliment": 1.0,
    "tease": 1.0,
    "apology": 0.3,
    "insult": -1.0,
}


@dataclass(frozen=True, slots=True)
class Affect:
    """The analysis of one utterance. Immutable, JSON-serialisable, explainable."""

    interaction: InteractionHint
    valence: float
    arousal: float
    intensity: float
    confidence: float
    hits: tuple[str, ...]
    language: str

    def as_payload(self) -> dict[str, Any]:
        """Shape published on the bus and printed by the CLI."""

        return {
            "interaction": str(self.interaction),
            "valence": round(self.valence, 4),
            "arousal": round(self.arousal, 4),
            "intensity": round(self.intensity, 4),
            "confidence": round(self.confidence, 4),
            "hits": list(self.hits),
            "language": self.language,
        }


def _neutral(*, valence: float = 0.0, arousal: float = 0.0) -> Affect:
    return Affect(
        interaction=InteractionHint.NEUTRAL,
        valence=round(max(-1.0, min(1.0, valence)), 4),
        arousal=round(max(0.0, min(1.0, arousal)), 4),
        intensity=0.0,
        confidence=0.0,
        hits=(),
        language="und",
    )


@dataclass(frozen=True, slots=True)
class _Term:
    bucket: str
    term: str
    weight: float
    language: str
    words: int


@dataclass(frozen=True, slots=True)
class _Occurrence:
    bucket: str
    term: str
    weight: float
    start: int
    end: int
    multiplier: float
    negated: bool

    @property
    def signed(self) -> float:
        value = self.weight * self.multiplier
        return -value if self.negated else value


# ---------------------------------------------------------------------------
# analyzer
# ---------------------------------------------------------------------------
class AffectAnalyzer:
    """Lexicon scorer over one utterance. Cheap, pure and inspectable."""

    def __init__(
        self,
        *,
        threshold: float = 0.25,
        lexicon: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        if threshold <= 0:
            raise ValueError("threshold must be positive")
        self.threshold = float(threshold)
        source = LEXICON if lexicon is None else lexicon
        self._terms: tuple[_Term, ...] = tuple(
            sorted(
                (
                    _Term(bucket, term, float(weight), TERM_LANGUAGE.get(term, "und"), term.count(" ") + 1)
                    for bucket, terms in source.items()
                    for term, weight in terms.items()
                ),
                key=lambda item: (-len(item.term), item.term),
            )
        )
        self._buckets = tuple(source)
        self._negators = {term.casefold() for term in source.get("negator", {})}
        self._intensifiers = {term.casefold() for term in source.get("intensifier", {})}
        self._cjk_negators = tuple(term for term in self._negators if _CJK_RE.search(term))
        self._cjk_intensifiers = tuple(term for term in self._intensifiers if _CJK_RE.search(term))

    # -- public ------------------------------------------------------------
    def analyze(self, text: str) -> Affect:
        """Score ``text`` into an :class:`Affect`."""

        if not isinstance(text, str):
            raise TypeError("text must be a string")
        scan = " ".join(text.casefold().split())[:MAX_SCAN_CHARS]
        if not scan:
            return _neutral()

        words = [(match.group(0), match.start(), match.end()) for match in _WORD_RE.finditer(scan)]
        occurrences = self._occurrences(scan, words)
        scores = self._scores(occurrences)
        # Quality is structural, so it can win on a sentence with no lexicon hit.
        scores["quality"] = scores.get("quality", 0.0) + self._quality_signal(scan, words)

        winner, runner = self._select(scores)
        if winner is None and not occurrences:
            return _neutral(arousal=self._arousal(text, scan))
        arousal = self._arousal(text, scan)
        hits = tuple(dict.fromkeys(occ.term for occ in occurrences))

        counts: dict[str, int] = {}
        for occ in occurrences:
            language = TERM_LANGUAGE.get(occ.term)
            if language is not None:
                counts[language] = counts.get(language, 0) + 1
        language = max(counts, key=lambda code: counts[code]) if counts else "und"
        written = sum(occ.signed * _POLARITY.get(occ.bucket, 0.0) for occ in occurrences)
        magnitude = sum(abs(occ.signed) for occ in occurrences) or 1.0
        valence = max(-1.0, min(1.0, written / magnitude))

        if winner is None:
            return Affect(
                interaction=InteractionHint.NEUTRAL,
                valence=round(valence, 4),
                arousal=round(arousal, 4),
                intensity=0.0,
                confidence=0.0,
                hits=hits,
                language=language,
            )

        score = scores[winner]
        density = min(1.0, len(occurrences) / 3.0)
        margin = score / (score + runner) if score + runner > 0 else 1.0
        confidence = max(0.0, min(1.0, 0.55 * margin + 0.45 * density))
        return Affect(
            interaction=_BUCKET_HINT[winner],
            valence=round(valence, 4),
            arousal=round(arousal, 4),
            intensity=round(max(0.0, min(1.0, score)), 4),
            confidence=round(confidence, 4),
            hits=hits,
            language=language,
        )

    def magnitude(self, affect: Affect) -> float:
        """Relationship magnitude for an affect, clamped to ``0..1.6``.

        Neutral text contributes nothing; a mild compliment still moves the dial
        by 0.6; an intense one approaches the 1.6 ceiling rather than saturating
        the axis in a single sentence.
        """

        if affect.interaction is InteractionHint.NEUTRAL:
            return 0.0
        value = 0.6 + 0.9 * max(0.0, min(1.0, affect.intensity))
        return round(max(0.2, min(1.6, value)), 4)

    # -- matching ----------------------------------------------------------
    def _occurrences(self, scan: str, words: list[tuple[str, int, int]]) -> list[_Occurrence]:
        found: list[_Occurrence] = []
        claimed: list[tuple[int, int]] = []
        for item in self._terms:
            if item.bucket not in {"compliment", "insult", "apology", "tease"}:
                continue
            for start, end, index in self._spans(scan, words, item):
                if any(start < other_end and other_start < end for other_start, other_end in claimed):
                    continue
                claimed.append((start, end))
                found.append(
                    _Occurrence(
                        bucket=item.bucket,
                        term=item.term,
                        weight=item.weight,
                        start=start,
                        end=end,
                        multiplier=self._multiplier(scan, words, item, start, index),
                        negated=self._negated(scan, words, item, start, end, index),
                    )
                )
        found.sort(key=lambda occ: occ.start)
        return found

    def _spans(
        self, scan: str, words: list[tuple[str, int, int]], item: _Term
    ) -> list[tuple[int, int, int]]:
        """Return ``(start, end, token_index)`` for each occurrence of ``item``."""

        term = item.term
        if _CJK_RE.search(term):
            spans: list[tuple[int, int, int]] = []
            start = scan.find(term)
            while start != -1:
                spans.append((start, start + len(term), 0))
                start = scan.find(term, start + 1)
            return spans
        parts = term.split()
        return [
            (words[index][1], words[index + item.words - 1][2], index)
            for index in range(len(words) - item.words + 1)
            if all(words[index + offset][0] == parts[offset] for offset in range(item.words))
        ]

    def _multiplier(
        self,
        scan: str,
        words: list[tuple[str, int, int]],
        item: _Term,
        start: int,
        index: int,
    ) -> float:
        if _CJK_RE.search(item.term):
            window = scan[max(0, start - 4) : start]
            hits = sum(1 for term in self._cjk_intensifiers if term in window)
        else:
            preceding = words[max(0, index - 2) : index]
            hits = sum(1 for word, _, _ in preceding if word in self._intensifiers)
        if hits <= 0:
            return 1.0
        return 1.5 if hits == 1 else 2.0

    def _negated(
        self,
        scan: str,
        words: list[tuple[str, int, int]],
        item: _Term,
        start: int,
        end: int,
        index: int,
    ) -> bool:
        if _CJK_RE.search(item.term):
            before = scan[max(0, start - 4) : start]
            after = scan[end : end + 5]
            return any(neg in before for neg in self._cjk_negators) or any(
                neg in after for neg in self._cjk_negators
            )
        window = [word for word, _, _ in words[max(0, index - 3) : index]]
        return any(word in self._negators or word.endswith("n't") for word in window)

    # -- scoring -----------------------------------------------------------
    def _scores(self, occurrences: list[_Occurrence]) -> dict[str, float]:
        scores = dict.fromkeys({*self._buckets, *_SCORED}, 0.0)
        for occ in occurrences:
            scores[occ.bucket] = scores.get(occ.bucket, 0.0) + occ.signed

        positive = max((scores.get(bucket, 0.0) for bucket in _POSITIVE), default=0.0)
        negative = max((scores.get(bucket, 0.0) for bucket in _NEGATIVE), default=0.0)
        if positive > 0 and negative > 0:
            # Extremes decide, not totals: one hard insult outweighs praise.
            pos_peak = max(
                (occ.signed for occ in occurrences if occ.bucket in _POSITIVE and occ.signed > 0),
                default=0.0,
            )
            neg_peak = max(
                (occ.signed for occ in occurrences if occ.bucket in _NEGATIVE and occ.signed > 0),
                default=0.0,
            )
            if neg_peak >= pos_peak:
                for bucket in _POSITIVE:
                    scores[bucket] = min(scores.get(bucket, 0.0), 0.0)
            else:
                for bucket in _NEGATIVE:
                    scores[bucket] = min(scores.get(bucket, 0.0), 0.0)
        return scores

    def _quality_signal(self, scan: str, words: list[tuple[str, int, int]]) -> float:
        signals = 0
        if len(words) >= 20:
            signals += 1
        if "?" in scan or any(
            phrase in scan for phrase in ("どうして", "なぜ", "什么", "为什么", "怎么", "por qué", "cómo")
        ):
            signals += 1
        if any(phrase in scan for phrase in ("thank you", "thanks", "ありがとう", "谢谢", "gracias")):
            signals += 1
        if "vespera" in scan:
            signals += 1
        return min(0.6, 0.15 * signals)

    def _select(self, scores: Mapping[str, float]) -> tuple[str | None, float]:
        ranked = sorted(
            ((bucket, scores.get(bucket, 0.0)) for bucket in _SCORED),
            key=lambda pair: (-pair[1], pair[0]),
        )
        winner, score = ranked[0]
        runner = ranked[1][1] if len(ranked) > 1 else 0.0
        if score < self.threshold:
            return None, max(0.0, runner)
        return winner, max(0.0, min(runner, score))

    @staticmethod
    def _arousal(original: str, scan: str) -> float:
        letters = [char for char in original if char.isalpha()]
        caps = sum(1 for char in letters if char.isupper()) / len(letters) if letters else 0.0
        bangs = scan.count("!") + scan.count("！")
        run = len(re.findall(r"[!?！？]{2,}", scan))
        value = 0.15 * min(bangs, 4) + 0.10 * min(run, 3) + 0.45 * caps + 0.10 * min(len(original) / 400, 1)
        return max(0.0, min(1.0, value))
