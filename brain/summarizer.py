"""Conversation summarization for the long-term memory ledger.

Summaries serve two purposes: they keep the prompt small, and they give the
persona a narrative memory ("we argued about the GPU upgrade last Tuesday") that
raw embeddings cannot. The default path is extractive so it works with no model;
:class:`LLMSummarizer` upgrades to a local LLM when it is available.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from brain.llm import ChatMessage, LLMBackend, LLMRequest, collect_text
from brain.memory import Episode, MemoryStore

_STOPWORDS = frozenset(
    ["a", "an", "the", "and", "or", "but", "if", "then", "than", "that", "this", "these", "those", "i", "you", "he", "she", "it", "we", "they", "me", "my", "your", "his", "her", "its", "our", "their", "is", "are", "was", "were", "be", "been", "being", "am", "do", "does", "did", "not", "no", "yes", "to", "of", "in", "on", "at", "for", "with", "about", "into", "over", "after", "before", "from", "by", "as", "up", "down", "out", "so", "very", "just", "really", "maybe", "okay", "ok", "well", "what", "who", "how", "why", "when", "where", "can", "could", "would", "should", "will", "shall", "may", "might", "have", "has", "had"]
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?。！？])\s+|\n+")


def split_sentences(text: str) -> list[str]:
    return [chunk.strip() for chunk in _SENTENCE_SPLIT.split(text) if chunk and chunk.strip()]


def _keywords(text: str) -> Counter[str]:
    words = re.findall(r"[\w\u3040-\u30ff\u4e00-\u9fff']+", text.lower())
    return Counter(word for word in words if word not in _STOPWORDS and len(word) > 1)


@dataclass(frozen=True, slots=True)
class SummaryResult:
    text: str
    sentences: int
    episodes: int
    covers_from: float | None
    covers_to: float | None
    method: str


def extractive_summary(
    episodes: Sequence[Episode], *, max_sentences: int = 6, max_chars: int = 900
) -> SummaryResult:
    """Score sentences by keyword frequency, length and recency."""

    if not episodes:
        return SummaryResult("", 0, 0, None, None, "extractive")

    sentences: list[tuple[float, int, str]] = []
    frequency: Counter[str] = Counter()
    for episode in episodes:
        frequency.update(_keywords(episode.text))

    total = len(episodes)
    for index, episode in enumerate(episodes):
        recency = 0.5 + 0.5 * (index / max(1, total - 1))
        for sentence in split_sentences(f"{episode.role}: {episode.text}"):
            tokens = _keywords(sentence)
            if not tokens:
                continue
            score = sum(frequency[token] for token in tokens) / math.sqrt(len(tokens))
            score *= recency * (1.0 + episode.importance)
            sentences.append((score, index, sentence))

    sentences.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[tuple[int, str]] = []
    used_chars = 0
    for _score, index, sentence in sentences:
        if len(chosen) >= max_sentences:
            break
        if used_chars + len(sentence) > max_chars and chosen:
            continue
        chosen.append((index, sentence))
        used_chars += len(sentence)
    chosen.sort(key=lambda item: item[0])

    text = " ".join(sentence for _index, sentence in chosen).strip()
    return SummaryResult(
        text=text,
        sentences=len(chosen),
        episodes=total,
        covers_from=episodes[0].ts,
        covers_to=episodes[-1].ts,
        method="extractive",
    )


class LLMSummarizer:
    """Optional LLM-backed summariser with extractive fallback."""

    def __init__(self, backend: LLMBackend | None = None, *, max_sentences: int = 6) -> None:
        self.backend = backend
        self.max_sentences = max_sentences

    async def summarize(self, episodes: Sequence[Episode]) -> SummaryResult:
        if not episodes:
            return SummaryResult("", 0, 0, None, None, "none")
        if self.backend is None:
            return extractive_summary(episodes, max_sentences=self.max_sentences)

        transcript = "\n".join(
            f"{episode.role}: {episode.text[:600]}" for episode in episodes[-40:]
        )
        request = LLMRequest(
            messages=(
                ChatMessage(
                    "system",
                    "You compress conversation history for a desktop companion's long-term "
                    "memory. Write at most six plain sentences in third person about what "
                    "happened and how he felt. Preserve names, preferences and promises. "
                    "No preamble.",
                ),
                ChatMessage("user", transcript),
            ),
            temperature=0.3,
            max_tokens=320,
        )
        try:
            text, _stats = await collect_text(self.backend, request)
        except Exception:
            return extractive_summary(episodes, max_sentences=self.max_sentences)
        text = " ".join(text.split())
        if not text:
            return extractive_summary(episodes, max_sentences=self.max_sentences)
        return SummaryResult(
            text=text,
            sentences=len(split_sentences(text)),
            episodes=len(episodes),
            covers_from=episodes[0].ts,
            covers_to=episodes[-1].ts,
            method=self.backend.name,
        )


async def summarize_and_store(
    store: MemoryStore,
    *,
    summarizer: LLMSummarizer | None = None,
    min_episodes: int = 8,
    limit: int = 40,
    max_sentences: int = 6,
) -> SummaryResult | None:
    """Rollup helper: summarise unsummarised episodes and attach them."""

    episodes = store.unsummarized_episodes(limit=limit, min_count=min_episodes)
    if not episodes:
        return None
    engine = summarizer or LLMSummarizer()
    result = await engine.summarize(episodes)
    if not result.text:
        return None
    summary_id = store.add_summary(
        result.text,
        covers_from=result.covers_from,
        covers_to=result.covers_to,
        episodes=result.episodes,
    )
    store.attach_to_summary([episode.id for episode in episodes], summary_id)
    return result
