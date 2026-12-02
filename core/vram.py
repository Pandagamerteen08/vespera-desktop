"""VRAM + DDR5 residency scheduler for the 8 GB RTX 4060 budget.

The GPU also drives a 1440p display and the laptop panel, so the application
ceiling (7350 MB of 8192 MB) leaves room for DWM and the driver. Models are
either RESIDENT (VRAM), SLEEPING (weights copied to a DDR5 pool for fast
reload) or OFFLOADED (reload from NVMe).

The only public mutation path is :meth:`VRAMScheduler.burst`, an async context
manager used for time-sliced work such as a VLM screen scan. While the burst is
held, lower-priority offloadable residents are evicted; on exit they are
restored in priority order when headroom allows.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum

from core.events import EventBus, EventType, make_event

log = logging.getLogger(__name__)


class Residency(StrEnum):
    ABSENT = "absent"
    RESIDENT = "resident"
    SLEEPING = "sleeping"
    OFFLOADED = "offloaded"


class VRAMExhausted(RuntimeError):
    """Raised when a reservation cannot fit even after every eviction."""

    def __init__(self, needed_mb: int, available_mb: int) -> None:
        super().__init__(
            f"VRAM reservation of {needed_mb} MB cannot fit; "
            f"{available_mb} MB available under the ceiling"
        )
        self.needed_mb = needed_mb
        self.available_mb = available_mb


class EvolutionPolicy(StrEnum):
    """What to do when a model is displaced by a higher-priority burst."""

    RAM_FIRST = "ram_first"
    DISK_FIRST = "disk_first"


@dataclass(frozen=True, slots=True)
class ModelSpec:
    name: str
    role: str
    vram_mb: int
    priority: int = 1
    """Lower number == more important; avatar and LLM are 0-1."""
    offloadable: bool = True
    pinned: bool = False
    ddr5_mb: int | None = None
    """RAM footprint of the sleeping copy (defaults to ``vram_mb``)."""

    def __post_init__(self) -> None:
        if self.vram_mb < 0:
            raise ValueError("vram_mb must be >= 0")
        if self.role.strip() == "":
            raise ValueError("role must not be empty")

    @property
    def sleeping_cost_mb(self) -> int:
        return self.vram_mb if self.ddr5_mb is None else self.ddr5_mb


@dataclass(slots=True)
class ResidencyEntry:
    spec: ModelSpec
    state: Residency = Residency.ABSENT
    last_used: float = 0.0

    @property
    def resident_mb(self) -> int:
        return self.spec.vram_mb if self.state is Residency.RESIDENT else 0


@dataclass(frozen=True, slots=True)
class BurstLease:
    name: str
    granted_mb: int
    evicted: tuple[str, ...] = ()
    slept: tuple[str, ...] = ()
    eviction_mb: int = 0

    @property
    def displaced(self) -> bool:
        return bool(self.evicted)


@dataclass(frozen=True, slots=True)
class VRAMSnapshot:
    used_mb: int
    ceiling_mb: int
    physical_mb: int
    ddr5_pool_used_mb: int
    ddr5_pool_capacity_mb: int
    states: Mapping[str, str]
    pressure: float

    @property
    def headroom_mb(self) -> int:
        return self.ceiling_mb - self.used_mb

    @property
    def display_reserve_mb(self) -> int:
        return self.physical_mb - self.ceiling_mb

    @property
    def over_pressure(self) -> bool:
        """True when the scheduler is close enough to the ceiling to pace down."""

        return self.pressure >= 0.92


class VRAMScheduler:
    """Priority-aware, time-sliced GPU residency manager."""

    def __init__(
        self,
        *,
        ceiling_mb: int = 7350,
        physical_mb: int = 8192,
        ddr5_pool_mb: int = 2600,
        bus: EventBus | None = None,
        clock: Callable[[], float] | None = None,
        policy: EvolutionPolicy = EvolutionPolicy.RAM_FIRST,
    ) -> None:
        if not 0 < ceiling_mb <= physical_mb:
            raise ValueError("ceiling_mb must be within (0, physical_mb]")
        if ddr5_pool_mb < 0:
            raise ValueError("ddr5_pool_mb must be >= 0")
        self.ceiling_mb = ceiling_mb
        self.physical_mb = physical_mb
        self.ddr5_pool_mb = ddr5_pool_mb
        self.policy = policy
        self._bus = bus
        self._clock = clock or (lambda: 0.0)
        self._models: dict[str, ResidencyEntry] = {}
        self._ddr5_used_mb = 0
        self._lock = asyncio.Lock()
        self._bursts = 0

    # -- registration -------------------------------------------------------
    def register(self, spec: ModelSpec, *, resident: bool = False) -> ResidencyEntry:
        if spec.name in self._models:
            raise ValueError(f"model {spec.name!r} is already registered")
        entry = ResidencyEntry(spec=spec, state=Residency.ABSENT)
        self._models[spec.name] = entry
        if spec.vram_mb == 0:
            entry.state = Residency.RESIDENT  # CPU-pinned helper (VAD/embeddings)
        elif resident:
            if self.used_mb + spec.vram_mb > self.ceiling_mb:
                raise VRAMExhausted(spec.vram_mb, self.headroom_mb)
            entry.state = Residency.RESIDENT
            entry.last_used = self._clock()
        return entry

    def register_many(self, specs: Iterable[ModelSpec]) -> None:
        for spec in specs:
            self.register(spec)

    def spec(self, name: str) -> ModelSpec:
        return self._entry(name).spec

    def state_of(self, name: str) -> Residency:
        return self._entry(name).state

    def _entry(self, name: str) -> ResidencyEntry:
        try:
            return self._models[name]
        except KeyError as exc:
            raise KeyError(f"unknown model {name!r}") from exc

    # -- accounting ---------------------------------------------------------
    @property
    def used_mb(self) -> int:
        return sum(entry.resident_mb for entry in self._models.values())

    @property
    def headroom_mb(self) -> int:
        return self.ceiling_mb - self.used_mb

    @property
    def pressure(self) -> float:
        return self.used_mb / self.physical_mb if self.physical_mb else 0.0

    @property
    def ddr5_used_mb(self) -> int:
        return self._ddr5_used_mb

    def snapshot(self) -> VRAMSnapshot:
        return VRAMSnapshot(
            used_mb=self.used_mb,
            ceiling_mb=self.ceiling_mb,
            physical_mb=self.physical_mb,
            ddr5_pool_used_mb=self._ddr5_used_mb,
            ddr5_pool_capacity_mb=self.ddr5_pool_mb,
            states={name: str(entry.state) for name, entry in self._models.items()},
            pressure=round(self.pressure, 4),
        )

    # -- movement -----------------------------------------------------------
    def touch(self, name: str) -> None:
        self._entry(name).last_used = self._clock()

    def evict(self, name: str, *, target: Residency = Residency.OFFLOADED) -> int:
        """Displace a model, returning the VRAM freed."""

        if target is Residency.RESIDENT:
            raise ValueError("use ensure_resident() to make a model resident")
        entry = self._entry(name)
        if entry.state is not Residency.RESIDENT:
            return 0
        freed = entry.spec.vram_mb
        if entry.spec.vram_mb == 0:
            return 0
        target_state = target
        if target is Residency.SLEEPING and (
            self.policy is EvolutionPolicy.DISK_FIRST
            or self._ddr5_used_mb + entry.spec.sleeping_cost_mb > self.ddr5_pool_mb
        ):
            # DISK_FIRST trades reload latency for RAM headroom; RAM_FIRST only
            # falls back to disk when the DDR5 pool is genuinely exhausted.
            target_state = Residency.OFFLOADED
        if target_state is Residency.SLEEPING:
            self._ddr5_used_mb += entry.spec.sleeping_cost_mb
        entry.state = target_state
        log.info(
            "vram evict model=%s freed_mb=%d target=%s headroom_mb=%d",
            name,
            freed,
            target_state,
            self.headroom_mb,
        )
        return freed

    def _eviction_candidates(self, *, exclude: set[str]) -> list[ResidencyEntry]:
        candidates = [
            entry
            for entry in self._models.values()
            if entry.state is Residency.RESIDENT
            and entry.spec.vram_mb > 0
            and not entry.spec.pinned
            and entry.spec.offloadable
            and entry.spec.name not in exclude
        ]
        # Least important first; among equals, the largest footprint first so a
        # single eviction usually makes enough room.
        candidates.sort(
            key=lambda entry: (
                -entry.spec.priority,
                -entry.spec.vram_mb,
                entry.last_used,
            )
        )
        return candidates

    def make_room(self, need_mb: int, *, exclude: Iterable[str] = ()) -> tuple[int, list[ResidencyEntry]]:
        """Evict until ``need_mb`` fits. Returns (freed_mb, evicted_entries)."""

        blocked = set(exclude)
        evicted: list[ResidencyEntry] = []
        freed = 0
        for entry in self._eviction_candidates(exclude=blocked):
            if self.headroom_mb >= need_mb:
                break
            target = (
                Residency.SLEEPING
                if self._ddr5_used_mb + entry.spec.sleeping_cost_mb <= self.ddr5_pool_mb
                else Residency.OFFLOADED
            )
            freed += self.evict(entry.spec.name, target=target)
            evicted.append(entry)
        return freed, evicted

    def ensure_resident(self, name: str) -> bool:
        """Make ``name`` resident, evicting lower-priority models if required."""

        entry = self._entry(name)
        if entry.state is Residency.RESIDENT:
            entry.last_used = self._clock()
            return True
        if entry.spec.vram_mb == 0:
            entry.state = Residency.RESIDENT
            return True
        if self.headroom_mb < entry.spec.vram_mb:
            self.make_room(entry.spec.vram_mb, exclude=[name])
            if self.headroom_mb < entry.spec.vram_mb:
                raise VRAMExhausted(entry.spec.vram_mb, self.headroom_mb)
        if entry.state is Residency.SLEEPING:
            self._ddr5_used_mb = max(0, self._ddr5_used_mb - entry.spec.sleeping_cost_mb)
        entry.state = Residency.RESIDENT
        entry.last_used = self._clock()
        return True

    def _restore(self, entries: Iterable[ResidencyEntry]) -> None:
        for entry in sorted(entries, key=lambda item: item.spec.priority):
            if entry.spec.vram_mb > self.headroom_mb:
                log.info(
                    "vram restore skipped model=%s need_mb=%d headroom_mb=%d",
                    entry.spec.name,
                    entry.spec.vram_mb,
                    self.headroom_mb,
                )
                continue
            if entry.state is Residency.SLEEPING:
                self._ddr5_used_mb = max(0, self._ddr5_used_mb - entry.spec.sleeping_cost_mb)
            entry.state = Residency.RESIDENT
            entry.last_used = self._clock()

    # -- time-sliced bursts --------------------------------------------------
    @asynccontextmanager
    async def burst(self, name: str) -> AsyncIterator[BurstLease]:
        """Reserve VRAM for a short, high-priority job (e.g. a VLM scan).

        On exit, displaced models are restored if they still fit. If the GPU is
        already too full, raises :class:`VRAMExhausted` so the caller can skip
        the burst instead of paging the driver.
        """

        entry = self._entry(name)
        async with self._lock:
            if entry.state is Residency.RESIDENT:
                entry.last_used = self._clock()
                yield BurstLease(name=name, granted_mb=entry.spec.vram_mb)
                return
            _freed, evicted = self.make_room(
                entry.spec.vram_mb, exclude=[name]
            )
            if entry.spec.vram_mb > self.headroom_mb:
                raise VRAMExhausted(entry.spec.vram_mb, self.headroom_mb)
            if entry.state is Residency.SLEEPING:
                self._ddr5_used_mb = max(0, self._ddr5_used_mb - entry.spec.sleeping_cost_mb)
            entry.state = Residency.RESIDENT
            entry.last_used = self._clock()
            self._bursts += 1
            slept = tuple(
                item.spec.name for item in evicted if item.state is Residency.SLEEPING
            )
            lease = BurstLease(
                name=name,
                granted_mb=entry.spec.vram_mb,
                evicted=tuple(item.spec.name for item in evicted),
                slept=slept,
                eviction_mb=sum(item.spec.vram_mb for item in evicted),
            )
            log.info(
                "vram burst start model=%s granted_mb=%d evicted=%s used_mb=%d",
                name,
                lease.granted_mb,
                lease.evicted,
                self.used_mb,
            )
            try:
                yield lease
            finally:
                entry.state = Residency.SLEEPING
                if entry.spec.sleeping_cost_mb <= self.ddr5_pool_mb:
                    self._ddr5_used_mb = min(
                        self.ddr5_pool_mb,
                        self._ddr5_used_mb + entry.spec.sleeping_cost_mb,
                    )
                else:  # pragma: no cover - only for models larger than the RAM pool
                    entry.state = Residency.OFFLOADED
                self._restore(evicted)
                log.info(
                    "vram burst end model=%s used_mb=%d headroom_mb=%d",
                    name,
                    self.used_mb,
                    self.headroom_mb,
                )

    async def publish_snapshot(self) -> None:
        if self._bus is None:
            return
        snapshot = self.snapshot()
        await self._bus.publish(
            make_event(
                EventType.VRAM_SAMPLE,
                source="core.vram",
                payload={
                    "used_mb": snapshot.used_mb,
                    "ceiling_mb": snapshot.ceiling_mb,
                    "headroom_mb": snapshot.headroom_mb,
                    "pressure": snapshot.pressure,
                    "states": dict(snapshot.states),
                },
            )
        )

    def apply_profile(self, profile: HardwareProfileProtocol) -> None:  # pragma: no cover - wired in orchestrator
        """Adopt ceiling/pool values from a hardware profile at startup."""

        if profile.vram_ceiling_mb > self.physical_mb:
            raise ValueError("profile ceiling exceeds physical VRAM")
        self.ceiling_mb = profile.vram_ceiling_mb
        self.ddr5_pool_mb = profile.ddr5_model_pool_mb


class HardwareProfileProtocol:
    """Structural type for the fields ``apply_profile`` consumes."""

    vram_ceiling_mb: int
    ddr5_model_pool_mb: int
