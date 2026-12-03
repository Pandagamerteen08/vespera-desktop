"""Vespera brain — local LLM, prompt construction, structured decoding and memory."""

from __future__ import annotations

from brain.affect import Affect, AffectAnalyzer, InteractionHint
from brain.grammar import gbnf_for_schema, normalize, validate
from brain.llm import (
    ChatMessage,
    ConversationBuffer,
    GenerationStats,
    LlamaCppBackend,
    LLMBackend,
    LLMRequest,
    MockLLMBackend,
    OllamaBackend,
    TokenChunk,
    assert_loopback,
    collect_text,
    select_backend,
)
from brain.memory import (
    Episode,
    Fact,
    HashedEmbedder,
    MemoryStore,
    RecallHit,
    cosine,
    pack_vector,
    unpack_vector,
)
from brain.prompt import MasterPromptBuilder, PromptContext, language_name, system_message
from brain.summarizer import (
    LLMSummarizer,
    SummaryResult,
    extractive_summary,
    summarize_and_store,
)

__all__ = [
    "Affect",
    "AffectAnalyzer",
    "ChatMessage",
    "ConversationBuffer",
    "Episode",
    "Fact",
    "GenerationStats",
    "HashedEmbedder",
    "InteractionHint",
    "LLMBackend",
    "LLMSummarizer",
    "LLMRequest",
    "LlamaCppBackend",
    "MasterPromptBuilder",
    "MemoryStore",
    "MockLLMBackend",
    "OllamaBackend",
    "PromptContext",
    "RecallHit",
    "SummaryResult",
    "TokenChunk",
    "assert_loopback",
    "collect_text",
    "cosine",
    "extractive_summary",
    "gbnf_for_schema",
    "language_name",
    "normalize",
    "pack_vector",
    "select_backend",
    "summarize_and_store",
    "system_message",
    "unpack_vector",
    "validate",
]
