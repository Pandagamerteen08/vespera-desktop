"""Local LLM inference adapters (llama.cpp and Ollama) plus a mock backend.

Everything here speaks to a local process over loopback or an in-process library.
No cloud endpoint exists in this codebase by design; :func:`assert_loopback`
refuses any non-loopback Ollama base URL.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger(__name__)


def assert_loopback(url: str) -> str:
    """Reject non-loopback inference endpoints (100% local mandate)."""

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"unsupported inference URL scheme: {parsed.scheme!r}")
    host = parsed.hostname or ""
    if host == "localhost":
        return url
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            f"inference endpoint must be a loopback address, got host {host!r}"
        ) from exc
    if not address.is_loopback:
        raise ValueError(f"inference endpoint must be loopback, got {host!r}")
    return url


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: str
    content: str

    def __post_init__(self) -> None:
        if self.role not in {"system", "user", "assistant", "tool"}:
            raise ValueError(f"invalid chat role {self.role!r}")

    def as_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass(frozen=True, slots=True)
class LLMRequest:
    messages: tuple[ChatMessage, ...]
    temperature: float = 0.8
    top_p: float = 0.92
    top_k: int = 40
    repeat_penalty: float = 1.08
    max_tokens: int = 512
    stop: tuple[str, ...] = ()
    grammar: str | None = None
    seed: int | None = None

    def __post_init__(self) -> None:
        if not self.messages:
            raise ValueError("LLMRequest requires at least one message")
        if not 0.0 <= self.temperature <= 2.0:
            raise ValueError("temperature must be within [0, 2]")
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")


@dataclass(frozen=True, slots=True)
class TokenChunk:
    text: str
    index: int
    done: bool = False


@dataclass(frozen=True, slots=True)
class GenerationStats:
    tokens: int = 0
    duration_s: float = 0.0
    cancelled: bool = False

    @property
    def tokens_per_second(self) -> float:
        if self.duration_s <= 0:
            return 0.0
        return round(self.tokens / self.duration_s, 2)


@runtime_checkable
class LLMBackend(Protocol):
    name: str

    def stream(self, request: LLMRequest) -> AsyncIterator[TokenChunk]: ...

    async def health(self) -> bool: ...

    async def close(self) -> None: ...


class LlamaCppBackend:
    """In-process GGUF inference through llama-cpp-python with CUDA offload.

    The model is loaded lazily on first use so the orchestrator can start (and
    show the avatar) while weights are still paging in. VRAM residency is owned
    by :class:`core.vram.VRAMScheduler`; this class only reports its footprint.
    """

    name = "llama.cpp"

    def __init__(
        self,
        model_path: str,
        *,
        n_ctx: int = 8192,
        n_gpu_layers: int = -1,
        kv_cache_type: str = "q8_0",
        threads: int | None = None,
        vram_mb: int | None = None,
    ) -> None:
        self.model_path = model_path
        self.n_ctx = n_ctx
        self.n_gpu_layers = n_gpu_layers
        self.kv_cache_type = kv_cache_type
        self.threads = threads
        self.vram_mb = vram_mb
        self._llm: Any = None
        self._lock = asyncio.Lock()

    @property
    def loaded(self) -> bool:
        return self._llm is not None

    def _load(self) -> Any:
        if self._llm is not None:
            return self._llm
        try:
            from llama_cpp import Llama  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "llama-cpp-python is not installed. Run: pip install 'vespera[llm]' "
                "and ensure a CUDA build is selected for the RTX 4060."
            ) from exc
        kwargs: dict[str, Any] = {
            "model_path": self.model_path,
            "n_ctx": self.n_ctx,
            "n_gpu_layers": self.n_gpu_layers,
            "type_k": self.kv_cache_type,
            "type_v": self.kv_cache_type,
            "verbose": False,
        }
        if self.threads is not None:
            kwargs["n_threads"] = self.threads
        log.info("loading llama.cpp model path=%s n_ctx=%d", self.model_path, self.n_ctx)
        self._llm = Llama(**kwargs)  # pragma: no cover - requires GPU + weights
        return self._llm

    async def health(self) -> bool:
        try:
            import llama_cpp  # noqa: F401
        except ImportError:
            return False
        return True

    async def stream(self, request: LLMRequest) -> AsyncIterator[TokenChunk]:
        llm = await asyncio.to_thread(self._load)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[TokenChunk | None] = asyncio.Queue()
        cancelled = asyncio.Event()

        def produce() -> None:  # pragma: no cover - runs in a worker thread
            index = 0
            kwargs: dict[str, Any] = {
                "messages": [message.as_dict() for message in request.messages],
                "stream": True,
                "temperature": request.temperature,
                "top_p": request.top_p,
                "top_k": request.top_k,
                "repeat_penalty": request.repeat_penalty,
                "max_tokens": request.max_tokens,
            }
            if request.stop:
                kwargs["stop"] = list(request.stop)
            if request.seed is not None:
                kwargs["seed"] = request.seed
            if request.grammar:
                kwargs["grammar"] = request.grammar
            try:
                for chunk in llm.create_chat_completion(**kwargs):
                    if cancelled.is_set():
                        break
                    delta = (chunk.get("choices") or [{}])[0].get("delta", {})
                    text = delta.get("content") or ""
                    if text:
                        loop.call_soon_threadsafe(
                            queue.put_nowait, TokenChunk(text=text, index=index)
                        )
                        index += 1
            except Exception as exc:  # pragma: no cover - model/back-end failure
                loop.call_soon_threadsafe(queue.put_nowait, exc)  # type: ignore[arg-type]
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        async with self._lock:
            future = asyncio.ensure_future(asyncio.to_thread(produce))
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    if isinstance(item, Exception):
                        raise item
                    assert isinstance(item, TokenChunk)
                    yield item
            finally:
                cancelled.set()
                await future

    async def close(self) -> None:
        self._llm = None


class OllamaBackend:
    """Streaming chat against a locally running Ollama daemon.

    Only ``127.0.0.1`` / ``::1`` / ``localhost`` are accepted. The HTTP call runs
    in a worker thread so the event loop keeps rendering the avatar.
    """

    name = "ollama"

    def __init__(
        self,
        *,
        model: str = "qwen2.5:7b-instruct-q4_K_M",
        base_url: str = "http://127.0.0.1:11434",
        keep_alive: str = "30m",
        timeout_s: float = 120.0,
    ) -> None:
        self.model = model
        self.base_url = assert_loopback(base_url.rstrip("/"))
        self.keep_alive = keep_alive
        self.timeout_s = timeout_s

    async def health(self) -> bool:
        def check() -> bool:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/tags", timeout=2) as response:
                    return response.status == 200
            except Exception:
                return False

        return await asyncio.to_thread(check)

    async def stream(self, request: LLMRequest) -> AsyncIterator[TokenChunk]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [message.as_dict() for message in request.messages],
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": request.temperature,
                "top_p": request.top_p,
                "top_k": request.top_k,
                "repeat_penalty": request.repeat_penalty,
                "num_predict": request.max_tokens,
            },
        }
        if request.stop:
            payload["options"]["stop"] = list(request.stop)
        if request.seed is not None:
            payload["options"]["seed"] = request.seed
        if request.grammar:
            # Ollama supports llama.cpp grammar strings directly.
            payload["options"]["grammar"] = request.grammar

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[TokenChunk | BaseException | None] = asyncio.Queue()
        cancelled = asyncio.Event()

        def produce() -> None:  # pragma: no cover - network/thread path
            index = 0
            body = json.dumps(payload).encode("utf-8")
            http_request = urllib.request.Request(
                f"{self.base_url}/api/chat",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(http_request, timeout=self.timeout_s) as response:
                    for raw_line in response:
                        if cancelled.is_set():
                            break
                        line = raw_line.strip()
                        if not line:
                            continue
                        message = json.loads(line)
                        if message.get("error"):
                            raise RuntimeError(f"ollama error: {message['error']}")
                        text = (message.get("message") or {}).get("content") or ""
                        if text:
                            loop.call_soon_threadsafe(
                                queue.put_nowait, TokenChunk(text=text, index=index)
                            )
                            index += 1
                        if message.get("done"):
                            break
            except Exception as exc:
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        future = asyncio.ensure_future(asyncio.to_thread(produce))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            cancelled.set()
            await future

    async def close(self) -> None:
        return None


class MockLLMBackend:
    """Deterministic backend for tests, CI and offline development."""

    name = "mock"

    def __init__(
        self,
        response: str = "Mmh. You're finally paying attention to me?",
        *,
        delay_s: float = 0.0,
        fail_with: BaseException | None = None,
        tokens: Sequence[str] | None = None,
    ) -> None:
        self.response = response
        self.delay_s = delay_s
        self.fail_with = fail_with
        self._tokens = tuple(tokens) if tokens is not None else None
        self.requests: list[LLMRequest] = []
        self.closed = False
        self.cancelled = False

    def _split(self) -> tuple[str, ...]:
        if self._tokens is not None:
            return self._tokens
        words = self.response.split(" ")
        return tuple(word + (" " if index < len(words) - 1 else "") for index, word in enumerate(words))

    async def health(self) -> bool:
        return True

    async def stream(self, request: LLMRequest) -> AsyncIterator[TokenChunk]:
        self.requests.append(request)
        for index, token in enumerate(self._split()):
            if self.cancelled:
                return
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            if self.fail_with is not None:
                raise self.fail_with
            yield TokenChunk(text=token, index=index)
        yield TokenChunk(text="", index=len(self._split()), done=True)

    async def cancel(self) -> None:
        self.cancelled = True

    async def close(self) -> None:
        self.closed = True


async def collect_text(
    backend: LLMBackend, request: LLMRequest, *, limit: int = 8192
) -> tuple[str, GenerationStats]:
    """Consume a full generation (used by the summarizer and tests)."""

    import time

    started = time.monotonic()
    parts: list[str] = []
    count = 0
    cancelled = False
    async for chunk in backend.stream(request):
        if chunk.done:
            break
        parts.append(chunk.text)
        count += 1
        if sum(len(part) for part in parts) >= limit:
            cancelled = True
            break
    return "".join(parts), GenerationStats(
        tokens=count, duration_s=time.monotonic() - started, cancelled=cancelled
    )


def select_backend(
    *,
    kind: str,
    model_path: str | None = None,
    ollama_model: str = "qwen2.5:7b-instruct-q4_K_M",
    n_ctx: int = 8192,
    kv_cache_type: str = "q8_0",
) -> LLMBackend:
    """Build the configured backend without touching a model file."""

    normalized = kind.strip().lower()
    if normalized in {"llama.cpp", "llamacpp", "gguf"}:
        if not model_path:
            raise ValueError("llama.cpp backend requires a model_path")
        return LlamaCppBackend(model_path, n_ctx=n_ctx, kv_cache_type=kv_cache_type)
    if normalized == "ollama":
        return OllamaBackend(model=ollama_model)
    if normalized == "mock":
        return MockLLMBackend()
    raise ValueError(f"unknown LLM backend {kind!r}")


@dataclass(slots=True)
class ConversationBuffer:
    """Rolling chat history with a token-ish budget."""

    max_messages: int = 24
    max_chars: int = 12_000
    messages: list[ChatMessage] = field(default_factory=list)

    def append(self, role: str, content: str) -> None:
        if not content.strip():
            return
        self.messages.append(ChatMessage(role=role, content=content))
        self._trim()

    def _trim(self) -> None:
        while len(self.messages) > self.max_messages:
            self.messages.pop(0)
        while sum(len(message.content) for message in self.messages) > self.max_chars and self.messages:
            self.messages.pop(0)

    def clear(self) -> None:
        self.messages.clear()

    def snapshot(self) -> tuple[ChatMessage, ...]:
        return tuple(self.messages)
