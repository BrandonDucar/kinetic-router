"""Kinetic Router — absorb hits, store capacity, redistribute it.

Dependency-free (Python 3.10+ stdlib only). Traffic spikes, rate limits,
failures, expensive requests and idle quota are absorbed and stored as
reusable "energy" (credits / cache / queued work / headroom), then
released to the request that needs it — a fallback provider, a cache
hit, a delayed job, or a subsidy that makes urgent work affordable.

Every decision emits an immutable, hash-chained receipt. Nothing here
calls a network, spends money, or sends anything externally; providers
are abstract capacity pools the caller maps onto real models, APIs,
channels, or agents.

Units: ``estimated_cost``, ``max_cost``, provider quota, and stored
energy all share one abstract unit chosen by the caller. A provider's
quota is debited by ``estimated_cost`` (not the multiplied price);
``cost_multiplier`` expresses relative price for scoring and budgets.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping

__version__ = "1.0.0"

__all__ = [
    "Action",
    "DuplicateRequestError",
    "KineticRouter",
    "KineticRouterError",
    "Provider",
    "Receipt",
    "Request",
    "RouterConfig",
    "UnknownProviderError",
    "ValidationError",
    "__version__",
]

# Numeric ceilings: generous for real workloads, small enough that no
# score/cost computation can overflow to inf.
_MAX_COST = 1e12
_MAX_MULTIPLIER = 1e6
_MAX_LATENCY = 1e6
_MAX_QUOTA = 1e15
_MAX_ENERGY = 1e15
_MAX_TICKS = 10**9


class KineticRouterError(Exception):
    """Base class for all Kinetic Router errors."""


class ValidationError(KineticRouterError, ValueError):
    """An input violated the documented contract."""


class UnknownProviderError(KineticRouterError, ValueError):
    """A provider name does not exist in this router."""


class DuplicateRequestError(KineticRouterError, ValueError):
    """A request id was routed twice (ids are idempotency keys)."""


def _check_number(name: str, value: object, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be a number, got {type(value).__name__}")
    v = float(value)
    if not math.isfinite(v):
        raise ValidationError(f"{name} must be finite, got {v}")
    if not lo <= v <= hi:
        raise ValidationError(f"{name} must be in [{lo}, {hi}], got {v}")
    return v


def _check_int(name: str, value: object, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an int, got {type(value).__name__}")
    if not lo <= value <= hi:
        raise ValidationError(f"{name} must be in [{lo}, {hi}], got {value}")
    return value


def _check_str(name: str, value: object, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a str, got {type(value).__name__}")
    if not value or len(value) > max_len:
        raise ValidationError(f"{name} must be 1..{max_len} characters")
    if any(ord(c) < 0x20 or ord(c) == 0x7F or 0xD800 <= ord(c) <= 0xDFFF
           for c in value):
        raise ValidationError(f"{name} must not contain control characters")
    return value


def _check_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _debit(balance: float, amount: float) -> float:
    remaining = balance - amount
    if amount and math.fsum((remaining, amount, -balance)) > 0:
        remaining = math.nextafter(remaining, 0.0)
    return remaining


def _normalized_request(req: "Request") -> "Request":
    """Read each field exactly once into a plain Request with coerced
    values, so subclass properties / exotic float subclasses cannot
    change values between validation and use (TOCTOU)."""
    fields = {
        "id": req.id, "task_type": req.task_type, "urgency": req.urgency,
        "estimated_cost": req.estimated_cost, "cache_key": req.cache_key,
        "cacheability": req.cacheability, "failure_risk": req.failure_risk,
        "max_cost": req.max_cost,
        "preferred_max_latency": req.preferred_max_latency,
        "preferred_min_throughput": req.preferred_min_throughput,
        "max_price_per_unit": req.max_price_per_unit,
        "data_policy": req.data_policy, "requires_tools": req.requires_tools,
        "affinity_key": req.affinity_key,
    }
    out = Request(
        id=fields["id"], task_type=fields["task_type"],
        urgency=float(fields["urgency"]) if isinstance(
            fields["urgency"], (int, float))
        and not isinstance(fields["urgency"], bool) else fields["urgency"],
        estimated_cost=float(fields["estimated_cost"]) if isinstance(
            fields["estimated_cost"], (int, float))
        and not isinstance(fields["estimated_cost"], bool)
        else fields["estimated_cost"],
        cache_key=fields["cache_key"],
        cacheability=float(fields["cacheability"]) if isinstance(
            fields["cacheability"], (int, float))
        and not isinstance(fields["cacheability"], bool)
        else fields["cacheability"],
        failure_risk=float(fields["failure_risk"]) if isinstance(
            fields["failure_risk"], (int, float))
        and not isinstance(fields["failure_risk"], bool)
        else fields["failure_risk"],
        max_cost=float(fields["max_cost"]) if isinstance(
            fields["max_cost"], (int, float))
        and not isinstance(fields["max_cost"], bool) else fields["max_cost"],
        preferred_max_latency=fields["preferred_max_latency"],
        preferred_min_throughput=fields["preferred_min_throughput"],
        max_price_per_unit=fields["max_price_per_unit"],
        data_policy=fields["data_policy"],
        requires_tools=fields["requires_tools"],
        affinity_key=fields["affinity_key"],
    )
    out.validate()
    # Coerce remaining optional numerics now that they are known-valid.
    for name in ("preferred_max_latency", "preferred_min_throughput",
                 "max_price_per_unit"):
        v = getattr(out, name)
        if v is not None:
            setattr(out, name, float(v))
    return out


def _normalized_provider(p: "Provider") -> "Provider":
    fields = {name: getattr(p, name) for name in (
        "name", "cost_multiplier", "latency", "quota_capacity",
        "quota_remaining", "reliability", "cooldown_ticks",
        "cache_hit_rate", "cache_discount", "latency_p50", "latency_p90",
        "throughput_p50", "throughput_p90", "tool_call_quality",
        "data_collection", "zdr")}
    out = Provider(**fields)
    out.validate()
    for name, v in fields.items():
        if isinstance(v, float) and type(v) is not float:
            setattr(out, name, float(v))
    return out


class Action(str, Enum):
    ROUTE = "route"          # send to a provider now
    CACHE = "cache"          # serve from stored answer, absorb the saving
    DELAY = "delay"          # queue it; release when capacity returns
    FALLBACK = "fallback"    # reroute after a failure/429
    ABSORB = "absorb"        # take the hit into stored capacity, no route yet


@dataclass
class Request:
    """One unit of work asking for capacity.

    ``id`` is an idempotency key: routing the same id twice raises
    :class:`DuplicateRequestError` unless the config opts out.
    ``max_cost`` is a hard budget cap (see ``allow_over_budget_route``).
    """

    id: str
    task_type: str = "generic"
    urgency: float = 0.5          # 0 = whenever, 1 = now or it dies
    estimated_cost: float = 1.0   # abstract credits at multiplier 1.0
    cache_key: str | None = None
    cacheability: float = 0.0     # 0 = never cache, 1 = fully cacheable
    failure_risk: float = 0.0     # 0..1, caller's prior this request fails
    max_cost: float | None = None  # hard budget cap, if any
    # Provider-selection preferences (soft unless noted):
    preferred_max_latency: float | None = None   # soft: deprioritize slower
    preferred_min_throughput: float | None = None  # soft: deprioritize slower
    max_price_per_unit: float | None = None  # hard: effective multiplier ceiling
    data_policy: str = "allow"    # "allow" | "deny" (no collection) | "zdr"
    requires_tools: bool = False  # score by provider tool-call quality
    affinity_key: str | None = None  # conversation id; stick to warm provider

    def validate(self) -> None:
        _check_str("request id", self.id, 128)
        _check_str("task_type", self.task_type, 64)
        _check_number("urgency", self.urgency, 0.0, 1.0)
        _check_number("cacheability", self.cacheability, 0.0, 1.0)
        _check_number("failure_risk", self.failure_risk, 0.0, 1.0)
        _check_number("estimated_cost", self.estimated_cost, 0.0, _MAX_COST)
        if self.max_cost is not None:
            _check_number("max_cost", self.max_cost, 0.0, _MAX_COST)
        if self.cache_key is not None:
            _check_str("cache_key", self.cache_key, 256)
        if self.preferred_max_latency is not None:
            _check_number("preferred_max_latency",
                          self.preferred_max_latency, 1e-9, _MAX_LATENCY)
        if self.preferred_min_throughput is not None:
            _check_number("preferred_min_throughput",
                          self.preferred_min_throughput, 1e-9, 1e12)
        if self.max_price_per_unit is not None:
            _check_number("max_price_per_unit", self.max_price_per_unit,
                          0.0, _MAX_MULTIPLIER)
        if self.data_policy not in ("allow", "deny", "zdr"):
            raise ValidationError(
                f"data_policy must be allow/deny/zdr, got {self.data_policy!r}")
        _check_bool("requires_tools", self.requires_tools)
        if self.affinity_key is not None:
            _check_str("affinity_key", self.affinity_key, 256)


@dataclass
class Provider:
    """An abstract capacity pool: a model, API, channel, or agent."""

    name: str
    cost_multiplier: float = 1.0
    latency: float = 1.0          # relative units; lower is faster
    quota_capacity: float = 100.0
    quota_remaining: float = 100.0
    reliability: float = 0.95     # 0..1 historical success rate
    cooldown_ticks: int = 0       # >0 while absorbing a 429/failure
    # Measured provider profile (caller-fed, e.g. from gateway stats):
    cache_hit_rate: float = 0.0   # 0..1 share of requests hitting prompt cache
    cache_discount: float = 0.0   # 0..1 price fraction saved on a cache hit
    latency_p50: float | None = None
    latency_p90: float | None = None
    throughput_p50: float | None = None  # tokens/sec or caller's unit
    throughput_p90: float | None = None
    tool_call_quality: float = 1.0  # 0..1 well-formed tool-call rate
    data_collection: bool = False   # provider may store/train on inputs
    zdr: bool = False               # zero-data-retention endpoint

    def validate(self) -> None:
        _check_str("provider name", self.name, 128)
        _check_number("cost_multiplier", self.cost_multiplier, 1e-9, _MAX_MULTIPLIER)
        _check_number("latency", self.latency, 1e-9, _MAX_LATENCY)
        _check_number("quota_capacity", self.quota_capacity, 0.0, _MAX_QUOTA)
        _check_number("quota_remaining", self.quota_remaining, 0.0, _MAX_QUOTA)
        if float(self.quota_remaining) > float(self.quota_capacity):
            raise ValidationError("quota_remaining must not exceed quota_capacity")
        _check_number("reliability", self.reliability, 0.0, 1.0)
        _check_int("cooldown_ticks", self.cooldown_ticks, 0, _MAX_TICKS)
        _check_number("cache_hit_rate", self.cache_hit_rate, 0.0, 1.0)
        _check_number("cache_discount", self.cache_discount, 0.0, 1.0)
        _check_number("tool_call_quality", self.tool_call_quality, 0.0, 1.0)
        for name in ("latency_p50", "latency_p90"):
            if getattr(self, name) is not None:
                _check_number(name, getattr(self, name), 1e-9, _MAX_LATENCY)
        for name in ("throughput_p50", "throughput_p90"):
            if getattr(self, name) is not None:
                _check_number(name, getattr(self, name), 1e-9, 1e12)
        if (self.latency_p50 is not None and self.latency_p90 is not None
                and self.latency_p90 < self.latency_p50):
            raise ValidationError("latency_p90 must be >= latency_p50")
        if (self.throughput_p50 is not None and self.throughput_p90 is not None
                and self.throughput_p90 < self.throughput_p50):
            raise ValidationError("throughput_p90 must be >= throughput_p50")
        _check_bool("data_collection", self.data_collection)
        _check_bool("zdr", self.zdr)
        if self.data_collection and self.zdr:
            raise ValidationError(
                "data_collection and zdr are contradictory")

    @property
    def effective_multiplier(self) -> float:
        """List price adjusted for measured prompt-cache economics:
        what a typical request actually costs at this provider."""
        return self.cost_multiplier * (
            1.0 - self.cache_hit_rate * self.cache_discount)

    @property
    def quota_fraction(self) -> float:
        if self.quota_capacity == 0:
            return 0.0
        return max(0.0, min(1.0, self.quota_remaining / self.quota_capacity))

    @property
    def available(self) -> bool:
        return self.cooldown_ticks <= 0 and self.quota_remaining > 0


@dataclass(frozen=True)
class Receipt:
    """Immutable proof of one routing decision, hash-chained to the last.

    ``receipt_hash`` is SHA-256 over the canonical JSON of every other
    field (including ``prev_hash``), so tampering with any retained
    receipt — or reordering/dropping one — breaks ``verify_receipts()``.
    """

    seq: int
    request_id: str
    action: Action
    provider: str | None
    reasons: tuple[str, ...]
    scores: Mapping[str, float] = field(default_factory=dict)
    estimated_cost: float = 0.0
    energy_applied: float = 0.0    # stored capacity spent on this request
    energy_absorbed: float = 0.0   # capacity this decision stored
    energy_before: float = 0.0
    energy_after: float = 0.0
    quota_after: Mapping[str, float] = field(default_factory=dict)
    prev_hash: str = ""
    receipt_hash: str = ""

    def _canonical(self) -> dict:
        return {
            "seq": self.seq,
            "request_id": self.request_id,
            "action": self.action.value,
            "provider": self.provider,
            "reasons": list(self.reasons),
            "scores": dict(self.scores),
            "estimated_cost": self.estimated_cost,
            "energy_applied": self.energy_applied,
            "energy_absorbed": self.energy_absorbed,
            "energy_before": self.energy_before,
            "energy_after": self.energy_after,
            "quota_after": dict(self.quota_after),
            "prev_hash": self.prev_hash,
        }

    def compute_hash(self) -> str:
        blob = json.dumps(
            self._canonical(), sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def to_dict(self) -> dict:
        d = self._canonical()
        d["receipt_hash"] = self.receipt_hash
        return d


@dataclass
class RouterConfig:
    cache_threshold: float = 0.5        # min cacheability to serve/store cache
    delay_urgency_ceiling: float = 0.4  # at/below this, delay beats overpaying
    quota_pressure_floor: float = 0.15   # below this fraction, provider is "hot"
    subsidy_urgency_floor: float = 0.7  # stored energy subsidizes urgent work
    failure_absorb_rate: float = 0.5    # fraction of failed cost stored as energy
    rate_limit_absorb_bonus: float = 1.0  # extra energy banked from a 429 lesson
    cooldown_ticks_on_429: int = 3
    cooldown_ticks_on_failure: int = 1
    max_energy: float = 1000.0
    # Hardening / bounds. All structures are bounded so a hostile or
    # buggy caller cannot grow memory without limit.
    max_delayed: int = 10_000           # queued requests; overflow is dropped loudly
    cache_max_entries: int = 10_000     # LRU-evicted
    cache_ttl_ticks: int | None = None  # None = entries never expire
    max_providers: int = 1_000
    max_tracked_requests: int = 100_000  # idempotency/absorb ledgers (LRU)
    max_receipts: int | None = 100_000  # None = retain all; else keep newest N
    max_delay_ticks: int | None = None  # queued work expires after this age
    delay_aging_per_tick: float = 0.01  # queued work gains urgency, anti-starvation
    allow_over_budget_route: bool = False   # max_cost is hard unless opted in
    allow_duplicate_request_ids: bool = False
    cache_store_on_success: bool = True  # only confirmed answers enter the cache
    require_dispatch_for_outcomes: bool = True  # success/failure must follow a dispatch
    exploration_rate: float = 0.0   # share of routes exploring near-best providers
    exploration_seed: int = 0       # deterministic exploration sequence
    exploration_band: float = 5.0   # explore only within this score of best
    affinity_bonus: float = 2.0     # score bonus for the warm affinity provider

    def validate(self) -> None:
        for name in ("cache_threshold", "delay_urgency_ceiling",
                     "quota_pressure_floor", "subsidy_urgency_floor",
                     "failure_absorb_rate", "delay_aging_per_tick"):
            _check_number(name, getattr(self, name), 0.0, 1.0)
        _check_number("rate_limit_absorb_bonus", self.rate_limit_absorb_bonus,
                      0.0, _MAX_COST)
        _check_number("max_energy", self.max_energy, 0.0, _MAX_ENERGY)
        _check_int("cooldown_ticks_on_429", self.cooldown_ticks_on_429, 0, _MAX_TICKS)
        _check_int("cooldown_ticks_on_failure", self.cooldown_ticks_on_failure,
                   0, _MAX_TICKS)
        _check_int("max_delayed", self.max_delayed, 0, 10**7)
        _check_int("cache_max_entries", self.cache_max_entries, 0, 10**7)
        if self.cache_ttl_ticks is not None:
            _check_int("cache_ttl_ticks", self.cache_ttl_ticks, 0, _MAX_TICKS)
        _check_int("max_providers", self.max_providers, 1, 10**6)
        _check_int("max_tracked_requests", self.max_tracked_requests, 1, 10**8)
        if self.max_receipts is not None:
            _check_int("max_receipts", self.max_receipts, 1, 10**8)
        if self.max_delay_ticks is not None:
            _check_int("max_delay_ticks", self.max_delay_ticks, 0, _MAX_TICKS)
        for name in ("allow_over_budget_route", "allow_duplicate_request_ids",
                     "cache_store_on_success", "require_dispatch_for_outcomes"):
            _check_bool(name, getattr(self, name))
        _check_number("exploration_rate", self.exploration_rate, 0.0, 1.0)
        _check_int("exploration_seed", self.exploration_seed, 0, 2**63 - 1)
        _check_number("exploration_band", self.exploration_band, 0.0, 1e12)
        _check_number("affinity_bonus", self.affinity_bonus, 0.0, 1e12)


@dataclass
class _CacheEntry:
    filled_by: str
    cost: float          # actual cost paid by filler; caps hit savings
    stored_tick: int
    data_collection: bool = False
    zdr: bool = False


@dataclass
class _Delayed:
    seq: int
    enqueued_tick: int
    request: Request


class KineticRouter:
    """Absorb → store → redistribute, with a receipt for every decision.

    Thread-safe: every public method serializes on one reentrant lock,
    so quota, energy, queue, and receipt-sequence invariants hold under
    concurrent callers. Inputs are copied on entry; mutating a
    ``Request``/``Provider``/``RouterConfig`` after handing it over has
    no effect on the router.
    """

    def __init__(
        self,
        providers: list[Provider],
        config: RouterConfig | None = None,
        initial_energy: float = 0.0,
    ) -> None:
        self._lock = threading.RLock()
        if config is not None and not isinstance(config, RouterConfig):
            raise ValidationError("config must be a RouterConfig")
        if config is None:
            cfg = RouterConfig()
        else:
            _fields = {name: getattr(config, name) for name in (
                "cache_threshold", "delay_urgency_ceiling",
                "quota_pressure_floor", "subsidy_urgency_floor",
                "failure_absorb_rate", "rate_limit_absorb_bonus",
                "cooldown_ticks_on_429", "cooldown_ticks_on_failure",
                "max_energy", "max_delayed", "cache_max_entries",
                "cache_ttl_ticks", "max_providers", "max_tracked_requests",
                "max_receipts", "max_delay_ticks", "delay_aging_per_tick",
                "allow_over_budget_route", "allow_duplicate_request_ids",
                "cache_store_on_success", "require_dispatch_for_outcomes",
                "exploration_rate", "exploration_seed", "exploration_band",
                "affinity_bonus")}
            cfg = RouterConfig(**_fields)
        cfg.validate()
        for _name, _v in list(vars(cfg).items()):
            if isinstance(_v, float) and type(_v) is not float:
                setattr(cfg, _name, float(_v))
        if not isinstance(providers, (list, tuple)) or not providers:
            raise ValidationError("at least one provider is required")
        if len(providers) > cfg.max_providers:
            raise ValidationError(
                f"too many providers: {len(providers)} > max_providers={cfg.max_providers}")
        copied: dict[str, Provider] = {}
        for p in providers:
            if not isinstance(p, Provider):
                raise ValidationError("providers must be Provider instances")
            normalized = _normalized_provider(p)
            if normalized.name in copied:
                raise ValidationError("provider names must be unique")
            copied[normalized.name] = normalized
        _check_number("initial_energy", initial_energy, 0.0, _MAX_ENERGY)
        self._config = cfg
        self._providers = copied
        self._energy = min(float(initial_energy), float(cfg.max_energy))
        self._cache: OrderedDict[tuple[str, str], _CacheEntry] = OrderedDict()
        # (task_type, key, request_id) -> (provider, cost, tick, dc, zdr)
        self._pending_cache: OrderedDict[tuple[str, str, str], tuple] = OrderedDict()
        self._delayed: list[_Delayed] = []
        self._receipts: deque[Receipt] = deque()
        self._seq = 0
        self._clock = 0
        self._last_hash = ""
        self._anchor_seq = 0          # last dropped receipt (retention)
        self._anchor_hash = ""
        self._anchor_energy = self._energy
        self._seen_ids: OrderedDict[str, None] = OrderedDict()
        # id -> {"request": bound Request, "providers": {name: state},
        #        "succeeded": bool}; state in dispatched/success/failure
        self._attempts: OrderedDict[str, dict] = OrderedDict()
        self._absorbed_by: OrderedDict[str, float] = OrderedDict()
        self._affinity: OrderedDict[str, str] = OrderedDict()
        self._rng = random.Random(cfg.exploration_seed)

    # -- read-only views ---------------------------------------------------

    @property
    def config(self) -> RouterConfig:
        with self._lock:
            return replace(self._config)

    @property
    def energy(self) -> float:
        with self._lock:
            return self._energy

    @property
    def providers(self) -> Mapping[str, Provider]:
        """Snapshot copies; mutating them does not affect the router."""
        with self._lock:
            return MappingProxyType(
                {n: replace(p) for n, p in self._providers.items()})

    @property
    def receipts(self) -> tuple[Receipt, ...]:
        with self._lock:
            return tuple(self._receipts)

    @property
    def delayed(self) -> list[Request]:
        with self._lock:
            return [replace(d.request) for d in self._delayed]

    @property
    def cache(self) -> dict[str, str]:
        """ "task_type:cache_key" -> request_id that filled it."""
        with self._lock:
            return {f"{task}:{key}": e.filled_by
                for (task, key), e in self._cache.items()}

    # -- scoring ---------------------------------------------------------

    def _score(self, req: Request, p: Provider) -> float:
        """Lower is better. Blends cost, latency-vs-urgency, quota
        pressure, and failure risk adjusted by provider reliability."""
        cost = req.estimated_cost * p.effective_multiplier
        # Urgent work is scored on tail latency (p90), patient work on
        # the median (p50); fall back to the plain latency estimate.
        if req.urgency >= 0.7 and p.latency_p90 is not None:
            latency = p.latency_p90
        elif p.latency_p50 is not None:
            latency = p.latency_p50
        else:
            latency = p.latency
        latency_penalty = latency * (0.2 + 2.0 * req.urgency)
        quota_penalty = (1.0 - p.quota_fraction) ** 2 * 5.0
        if p.quota_fraction < self._config.quota_pressure_floor:
            quota_penalty += 10.0  # protect the last of a hot quota
        failure_penalty = req.failure_risk * (1.0 - p.reliability) * 20.0
        preference_penalty = 0.0
        if req.preferred_max_latency is not None:
            observed = p.latency_p90 or p.latency_p50 or p.latency
            if observed > req.preferred_max_latency:
                preference_penalty += 10.0  # soft: deprioritize, never exclude
        if req.preferred_min_throughput is not None:
            observed_t = p.throughput_p50
            if observed_t is None or observed_t < req.preferred_min_throughput:
                preference_penalty += 10.0
        if req.requires_tools:
            preference_penalty += (1.0 - p.tool_call_quality) * 20.0
        affinity = 0.0
        if (req.affinity_key
                and self._affinity.get(req.affinity_key) == p.name):
            affinity = self._config.affinity_bonus  # warm prompt cache
        return (cost + latency_penalty + quota_penalty + failure_penalty
                + preference_penalty - affinity)

    def _ranked(self, req: Request, exclude: str | None = None) -> list[tuple[float, Provider]]:
        # A provider must actually hold enough quota for this request;
        # routing into insufficient quota would oversubscribe it.
        ranked = [
            (self._score(req, p), p)
            for p in self._providers.values()
            if p.name != exclude
            and (req.data_policy == "allow"
                 or (req.data_policy == "deny" and not p.data_collection)
                 or (req.data_policy == "zdr" and p.zdr))
            and (req.max_price_per_unit is None
                 or p.cost_multiplier <= req.max_price_per_unit)  # hard cap: list price
            and p.cooldown_ticks <= 0
            and p.quota_remaining >= req.estimated_cost
            and (p.quota_remaining > 0 or req.estimated_cost == 0)
        ]
        ranked.sort(key=lambda t: (t[0], t[1].name))  # deterministic tie-break
        return ranked

    def _feasible(self, req: Request,
                  ranked: list[tuple[float, Provider]],
                  authority: Request | None = None,
                  ) -> list[tuple[float, Provider, float]]:
        """Budget-feasible candidates with their subsidy. Hard caps are
        checked against list price (worst case on a prompt-cache miss);
        effective price is for scoring only."""
        out = []
        for score, p in ranked:
            list_cost = req.estimated_cost * p.cost_multiplier
            if req.max_cost is None or list_cost <= req.max_cost:
                out.append((score, p, 0.0))
            elif ((authority or req).urgency >= self._config.subsidy_urgency_floor
                    and self._energy >= list_cost - req.max_cost):
                out.append((score, p, list_cost - req.max_cost))
            elif self._config.allow_over_budget_route:
                out.append((score, p, 0.0))
        # Never spend stored energy when an in-budget provider exists:
        # subsidy-free candidates outrank subsidized ones.
        out.sort(key=lambda t: (t[2] > 0, t[0], t[1].name))
        return out

    # -- receipt plumbing -------------------------------------------------

    def _emit(
        self,
        req: Request,
        action: Action,
        provider: str | None,
        reasons: list[str],
        scores: dict[str, float] | None = None,
        estimated_cost: float = 0.0,
        energy_applied: float = 0.0,
        energy_absorbed: float = 0.0,
        energy_before: float | None = None,
    ) -> Receipt:
        receipt = Receipt(
            seq=self._seq + 1,
            request_id=req.id,
            action=action,
            provider=provider,
            reasons=tuple(reasons),
            scores=MappingProxyType(
                {k: round(v, 4) for k, v in (scores or {}).items()}),
            estimated_cost=float(estimated_cost),
            energy_applied=float(energy_applied),
            energy_absorbed=float(energy_absorbed),
            energy_before=float(
                self._energy if energy_before is None else energy_before),
            energy_after=float(self._energy),
            quota_after=MappingProxyType(
                {n: round(p.quota_remaining, 4)
                 for n, p in self._providers.items()}),
            prev_hash=self._last_hash,
        )
        # Hash first: if serialization fails, no state has moved.
        receipt = replace(receipt, receipt_hash=receipt.compute_hash())
        self._seq += 1
        self._last_hash = receipt.receipt_hash
        self._receipts.append(receipt)
        if self._config.max_receipts is not None:
            while len(self._receipts) > self._config.max_receipts:
                dropped = self._receipts.popleft()
                self._anchor_seq = dropped.seq
                self._anchor_hash = dropped.receipt_hash
                self._anchor_energy = dropped.energy_after
        return receipt

    def verify_receipts(self) -> bool:
        """Re-derive the retained receipt chain: sequence, hashes, and
        energy continuity. Returns False on any tampering or gap."""
        with self._lock:
            prev_hash, prev_seq, prev_energy = (
                self._anchor_hash, self._anchor_seq, self._anchor_energy)
            try:
                for r in self._receipts:
                    if r.seq != prev_seq + 1 or r.prev_hash != prev_hash:
                        return False
                    if r.receipt_hash != r.compute_hash():
                        return False
                    amounts = (r.energy_before, r.energy_after,
                               r.energy_applied, r.energy_absorbed,
                               r.estimated_cost)
                    if not all(math.isfinite(v) and v >= 0 for v in amounts):
                        return False
                    if not math.isclose(r.energy_before, prev_energy,
                                        rel_tol=1e-9, abs_tol=1e-9):
                        return False
                    # Accounting identity: absorbed - applied = delta.
                    if not math.isclose(
                            r.energy_after - r.energy_before,
                            r.energy_absorbed - r.energy_applied,
                            rel_tol=1e-9, abs_tol=1e-9):
                        return False
                    if r.energy_after > self._config.max_energy + 1e-9:
                        return False
                    if any(not math.isfinite(v) or v < 0
                           for v in r.quota_after.values()):
                        return False
                    if r.action in (Action.ROUTE, Action.FALLBACK) \
                            and r.provider is None:
                        return False
                    if r.action in (Action.CACHE, Action.DELAY) \
                            and r.provider is not None:
                        return False
                    prev_hash, prev_seq, prev_energy = (
                        r.receipt_hash, r.seq, r.energy_after)
            except (ValueError, TypeError, AttributeError):
                return False
            return prev_hash == self._last_hash and prev_seq == self._seq

    # -- bounded ledgers ----------------------------------------------------

    def _track(self, ledger: OrderedDict, key, value=None) -> None:
        ledger[key] = value
        ledger.move_to_end(key)
        while len(ledger) > self._config.max_tracked_requests:
            ledger.popitem(last=False)

    def _absorb(self, req: Request, amount: float) -> float:
        """Store capacity, capped by max_energy and by a per-request
        lifetime cap (estimated cost + 429 bonus) so one request can
        never mint unbounded energy through repeated events."""
        if amount <= 0:
            return 0.0
        cap = req.estimated_cost + self._config.rate_limit_absorb_bonus
        already = self._absorbed_by.get(req.id, 0.0)
        allowed = max(0.0, cap - already)
        before = self._energy
        self._energy = min(self._config.max_energy,
                           self._energy + min(amount, allowed))
        gained = self._energy - before
        if gained > 0:
            self._track(self._absorbed_by, req.id, already + gained)
        return gained

    def _enqueue(self, req: Request, entry: _Delayed | None = None) -> bool:
        if len(self._delayed) >= self._config.max_delayed:
            return False
        # Re-delayed work keeps its original enqueue seq/tick so aging
        # (anti-starvation) is never reset by a failed release attempt.
        self._delayed.append(entry if entry is not None
                             else _Delayed(self._seq, self._clock, req))
        return True

    def _never_releasable(self, req: Request) -> bool:
        """Provably dead: no provider (ignoring cooldown/quota-now)
        could ever take it. Provider set is immutable, so this is exact."""
        for p in self._providers.values():
            if req.data_policy == "deny" and p.data_collection:
                continue
            if req.data_policy == "zdr" and not p.zdr:
                continue
            if (req.max_price_per_unit is not None
                    and p.cost_multiplier > req.max_price_per_unit):
                continue
            if p.quota_capacity >= req.estimated_cost:
                return False
        return True

    def _delay_receipt(self, req, reasons, scores, estimated_cost,
                       energy_before, absorbed=0.0, entry=None) -> Receipt:
        if entry is None and self._never_releasable(req):
            queued = False
            reasons = [*reasons, "never_releasable_dropped"]
        else:
            queued = self._enqueue(req, entry)
            reasons = ([*reasons, "queued"] if queued
                       else [*reasons, "queue_full_dropped"])
        if not queued:
            # Dropped work was never accepted; its id is not burned.
            self._seen_ids.pop(req.id, None)
        return self._emit(req, Action.DELAY, None, reasons, scores=scores,
                          estimated_cost=estimated_cost,
                          energy_absorbed=absorbed, energy_before=energy_before)

    # -- core routing ------------------------------------------------------

    def route(self, req: Request) -> Receipt:
        with self._lock:
            if not isinstance(req, Request):
                raise ValidationError("route() requires a Request")
            return self._route(_normalized_request(req), from_delay=False)

    def _route(self, req: Request, from_delay: bool,
               entry: _Delayed | None = None) -> Receipt:
        prefix = ["released_from_delay"] if from_delay else []
        energy_before = self._energy
        if not from_delay and not self._config.allow_duplicate_request_ids:
            if req.id in self._seen_ids:
                raise DuplicateRequestError(
                    f"request id already routed: {req.id!r}")
            self._track(self._seen_ids, req.id)

        # 1. Cache: a stored answer absorbs the saving. Entries are
        #    scoped by task_type, so one task cannot poison another's
        #    cache, and the saving is capped by the original cost.
        if (req.cache_key and req.cacheability > 0
                and req.cacheability >= self._config.cache_threshold):
            centry = self._cache.get((req.task_type, req.cache_key))
            policy_ok = centry is not None and (
                req.data_policy == "allow"
                or (req.data_policy == "deny" and not centry.data_collection)
                or (req.data_policy == "zdr" and centry.zdr))
            if centry is not None and policy_ok \
                    and not self._cache_expired(centry):
                self._cache.move_to_end((req.task_type, req.cache_key))
                absorbed = self._absorb(
                    req, min(centry.cost, req.estimated_cost))
                return self._emit(
                    req, Action.CACHE, None,
                    [*prefix, "cache_hit", f"filled_by:{centry.filled_by}",
                     "saving_absorbed"],
                    estimated_cost=0.0, energy_absorbed=absorbed,
                    energy_before=energy_before,
                )
            if centry is not None and self._cache_expired(centry):
                del self._cache[(req.task_type, req.cache_key)]

        ranked = self._ranked(req)
        scores = {p.name: s for s, p in ranked}

        # 2. Nothing can take it: queue (bounded). No energy is minted
        #    from work that has not happened.
        if not ranked:
            return self._delay_receipt(
                req, [*prefix, "no_provider_available"], scores, 0.0,
                energy_before, entry=entry)

        feasible = self._feasible(req, ranked, entry.request if entry else None)
        if not feasible:
            return self._delay_receipt(
                req, [*prefix, "over_budget",
                      "queued_for_cheaper_capacity"],
                scores, req.estimated_cost * ranked[0][1].cost_multiplier,
                energy_before, entry=entry)
        best = feasible[0][1]
        subsidy = feasible[0][2]
        explored = False
        if (not from_delay and self._config.exploration_rate > 0
                and len(feasible) > 1
                and self._rng.random() < self._config.exploration_rate):
            near = [(p, sub) for sc, p, sub in feasible[1:]
                    if sc <= feasible[0][0] + self._config.exploration_band]
            if near:
                best, subsidy = self._rng.choice(near)
                explored = True
        best_cost = req.estimated_cost * best.cost_multiplier
        over_budget_opt_in = (
            req.max_cost is not None and best_cost > req.max_cost
            and subsidy == 0.0)

        # 4. Low urgency + every provider hot: delay and protect quota.
        if (
            req.urgency <= self._config.delay_urgency_ceiling
            and all(p.quota_fraction < self._config.quota_pressure_floor
                    for _, p, _ in feasible)
        ):
            return self._delay_receipt(
                req, [*prefix, "all_providers_quota_hot", "low_urgency"],
                scores, best_cost, energy_before, entry=entry)

        reasons = [*prefix, "exploration" if explored else "best_score"]
        if over_budget_opt_in:
            reasons.append("over_budget_routed_anyway_opt_in")
        if (req.affinity_key
                and self._affinity.get(req.affinity_key) == best.name):
            reasons.append("cache_affinity")
        if subsidy:
            reasons.append("stored_energy_subsidy")
        if req.urgency >= self._config.subsidy_urgency_floor:
            reasons.append("urgent_latency_weighted")
        return self._dispatch(req, best, reasons, scores, subsidy, energy_before,
                              authority=entry.request if entry else None)

    def _dispatch(
        self,
        req: Request,
        provider: Provider,
        reasons: list[str],
        scores: dict[str, float],
        subsidy: float,
        energy_before: float,
        action: Action = Action.ROUTE,
        energy_absorbed: float = 0.0,
        authority: Request | None = None,
    ) -> Receipt:
        cost = req.estimated_cost * provider.effective_multiplier
        energy_before_debit = self._energy
        self._energy = _debit(self._energy, subsidy)
        subsidy = energy_before_debit - self._energy
        provider.quota_remaining = _debit(provider.quota_remaining,
                                          req.estimated_cost)
        if req.affinity_key:
            self._track(self._affinity, req.affinity_key, provider.name)
        attempt = self._attempts.get(req.id)
        if attempt is None:
            attempt = {"request": replace(authority or req), "providers": {},
                       "succeeded": False}
        else:
            attempt["request"] = replace(authority or req)
            attempt["succeeded"] = False  # fresh dispatch, fresh attempt
        attempt["providers"][provider.name] = "dispatched"
        self._track(self._attempts, req.id, attempt)
        if (req.cache_key and req.cacheability > 0
                and req.cacheability >= self._config.cache_threshold
                and self._config.cache_max_entries > 0):
            if self._config.cache_store_on_success:
                # Pending until record_success confirms the answer;
                # a failed dispatch can never poison the cache.
                # Multiple in-flight fillers coexist per key.
                self._track(
                    self._pending_cache, (req.task_type, req.cache_key, req.id),
                    (provider.name, req.estimated_cost, self._clock,
                     provider.data_collection, provider.zdr))
                reasons = [*reasons, "cache_pending"]
            elif self._store_cache(req, req.estimated_cost, provider):
                reasons = [*reasons, "cache_stored"]
        return self._emit(
            req, action, provider.name, reasons,
            scores=scores, estimated_cost=cost,
            energy_applied=subsidy, energy_absorbed=energy_absorbed,
            energy_before=energy_before,
        )

    def _store_cache(self, req: Request, cost: float,
                     provider: Provider | None = None) -> bool:
        if self._config.cache_max_entries == 0 or not req.cache_key:
            return False
        key = (req.task_type, req.cache_key)
        self._cache[key] = _CacheEntry(
            req.id, cost, self._clock,
            data_collection=bool(provider and provider.data_collection),
            zdr=bool(provider and provider.zdr))
        self._cache.move_to_end(key)
        while len(self._cache) > self._config.cache_max_entries:
            self._cache.popitem(last=False)
        return True

    def _cache_expired(self, entry: _CacheEntry) -> bool:
        ttl = self._config.cache_ttl_ticks
        return ttl is not None and self._clock - entry.stored_tick > ttl

    # -- absorbing outcomes -------------------------------------------------

    def _provider_or_raise(self, provider_name: object) -> Provider:
        if not isinstance(provider_name, str) or provider_name not in self._providers:
            raise UnknownProviderError(f"unknown provider: {provider_name!r}")
        return self._providers[provider_name]

    def _check_outcome(self, req_in: Request, provider_name: str,
                       kind: str) -> Request:
        """Bind the outcome to the dispatched request fingerprint and
        advance the attempt state machine. Fields on the outcome
        request other than id are ignored — cost, budget, urgency, and
        data policy are whatever was actually dispatched. Returns the
        bound request."""
        attempt = self._attempts.get(req_in.id)
        if attempt is None:
            if self._config.require_dispatch_for_outcomes:
                raise ValidationError(
                    f"{kind} reported for request {req_in.id!r} on provider "
                    f"{provider_name!r} without a prior dispatch")
            attempt = {"request": replace(req_in),
                       "providers": {provider_name: "dispatched"},
                       "succeeded": False}
            self._track(self._attempts, req_in.id, attempt)
        if attempt["succeeded"]:
            raise ValidationError(
                f"request {req_in.id!r} already succeeded; "
                f"{kind} outcome rejected")
        state = attempt["providers"].get(provider_name)
        if state != "dispatched":
            raise ValidationError(
                f"duplicate or undispatched {kind} event for request "
                f"{req_in.id!r} on provider {provider_name!r} "
                f"(attempt state: {state or 'none'})")
        attempt["providers"][provider_name] = kind
        if kind == "success":
            attempt["succeeded"] = True
        self._track(self._attempts, req_in.id, attempt)
        return replace(attempt["request"])

    def record_failure(
        self,
        req: Request,
        provider_name: str,
        status: int | None = None,
    ) -> Receipt:
        """A provider took a hit (429/failure). Absorb it: bank energy,
        cool the provider down, and redistribute the request to a
        fallback within budget — or queue it if nothing else can."""
        with self._lock:
            if not isinstance(req, Request):
                raise ValidationError("record_failure() requires a Request")
            req_in = _normalized_request(req)
            provider = self._provider_or_raise(provider_name)
            if status is not None:
                _check_int("status", status, 100, 599)
            req = self._check_outcome(req_in, provider_name, "failure")
            energy_before = self._energy
            is_429 = status == 429
            provider.cooldown_ticks = max(
                provider.cooldown_ticks,
                self._config.cooldown_ticks_on_429 if is_429
                else self._config.cooldown_ticks_on_failure,
            )
            if is_429:
                provider.quota_remaining = 0.0  # believe the provider: it's spent
            # A failed answer must never reach or remain in the cache.
            if req.cache_key:
                self._pending_cache.pop(
                    (req.task_type, req.cache_key, req.id), None)
                centry = self._cache.get((req.task_type, req.cache_key))
                if centry is not None and centry.filled_by == req.id:
                    del self._cache[(req.task_type, req.cache_key)]

            absorbed = self._absorb(
                req,
                req.estimated_cost * self._config.failure_absorb_rate
                + (self._config.rate_limit_absorb_bonus
                   if is_429 and req.estimated_cost > 0 else 0.0),
            )
            hit = "rate_limited_429" if is_429 else f"failure_{status or 'unknown'}"

            ranked = self._ranked(req, exclude=provider_name)
            scores = {p.name: s for s, p in ranked}
            feasible = self._feasible(req, ranked)
            if feasible:
                _, fallback, subsidy = feasible[0]
                reasons = [hit, f"absorbed_from:{provider_name}",
                           "redistributed_to_fallback"]
                if subsidy:
                    reasons.append("stored_energy_subsidy")
                if (req.max_cost is not None and subsidy == 0.0
                        and req.estimated_cost * fallback.cost_multiplier
                        > req.max_cost):
                    reasons.append("over_budget_routed_anyway_opt_in")
                return self._dispatch(
                    req, fallback, reasons, scores, subsidy,
                    energy_before, action=Action.FALLBACK,
                    energy_absorbed=absorbed)
            reasons = [hit, "fallback_over_budget" if ranked
                       else "no_fallback_available"]
            if self._never_releasable(req):
                queued = False
                reasons.append("never_releasable_dropped")
                self._seen_ids.pop(req.id, None)
            else:
                queued = self._enqueue(req)
                reasons.append("queued" if queued else "queue_full_dropped")
                if not queued:
                    self._seen_ids.pop(req.id, None)
            return self._emit(
                req, Action.ABSORB, provider_name,
                [*reasons, "impact_absorbed"],
                scores=scores, energy_absorbed=absorbed,
                energy_before=energy_before,
            )

    def record_success(self, req: Request, provider_name: str,
                       actual_cost: float) -> Receipt:
        """Underspend is idle capacity: absorb the saving. Confirms a
        pending cache entry from this dispatch, if any."""
        with self._lock:
            if not isinstance(req, Request):
                raise ValidationError("record_success() requires a Request")
            req_in = _normalized_request(req)
            provider = self._provider_or_raise(provider_name)
            _check_number("actual_cost", actual_cost, 0.0, _MAX_COST)
            req = self._check_outcome(req_in, provider_name, "success")
            energy_before = self._energy
            reasons = ["success"]
            if (req.cache_key and req.cacheability > 0
                    and req.cacheability >= self._config.cache_threshold):
                pending = self._pending_cache.pop(
                    (req.task_type, req.cache_key, req.id), None)
                if pending and pending[0] == provider_name:
                    ttl = self._config.cache_ttl_ticks
                    stale = ttl is not None and self._clock - pending[2] > ttl
                    # Entry cost is what was actually paid, so hits
                    # cannot absorb more than the filler spent.
                    if not stale and self._store_cache(
                            req, float(actual_cost), provider):
                        reasons.append("cache_stored")
            saving = max(0.0, req.estimated_cost - float(actual_cost))
            absorbed = self._absorb(req, saving)
            if saving:
                reasons.append("underspend_absorbed")
            return self._emit(
                req, Action.ABSORB, provider_name, reasons,
                estimated_cost=float(actual_cost), energy_absorbed=absorbed,
                energy_before=energy_before,
            )

    # -- redistribution -------------------------------------------------------

    def _effective_request(self, entry: _Delayed) -> Request:
        """Queued request with aged urgency applied, so aging moves
        release thresholds (hot-quota gate, subsidy floor), not just
        sort order."""
        waited = self._clock - entry.enqueued_tick
        eff = min(1.0, entry.request.urgency
                  + waited * self._config.delay_aging_per_tick)
        return replace(entry.request, urgency=eff)

    def _can_release(self, req: Request, authority: Request) -> bool:
        if (req.cache_key and req.cacheability > 0
                and req.cacheability >= self._config.cache_threshold):
            centry = self._cache.get((req.task_type, req.cache_key))
            if centry is not None and not self._cache_expired(centry) and (
                    req.data_policy == "allow"
                    or (req.data_policy == "deny"
                        and not centry.data_collection)
                    or (req.data_policy == "zdr" and centry.zdr)):
                return True
        ranked = self._ranked(req)
        if not ranked:
            return False
        feasible = self._feasible(req, ranked, authority)
        if not feasible:
            return False
        if (req.urgency <= self._config.delay_urgency_ceiling
                and all(p.quota_fraction < self._config.quota_pressure_floor
                        for _, p, _ in feasible)):
            return False
        return True

    def _release_delayed(self) -> list[Receipt]:
        """Try queued work, effective-urgency first (aging prevents
        starvation), FIFO among equals. Only true releases are
        returned; still-stuck work stays queued silently exactly once.
        Multiple passes let a cache hit fund a later subsidy."""
        released: list[Receipt] = []
        # Expire over-age queued work loudly, freeing queue slots.
        if self._config.max_delay_ticks is not None:
            keep = []
            for entry in self._delayed:
                if self._clock - entry.enqueued_tick > \
                        self._config.max_delay_ticks:
                    self._seen_ids.pop(entry.request.id, None)
                    self._emit(entry.request, Action.ABSORB, None,
                               ["delayed_expired", "dropped"],
                               energy_before=self._energy)
                else:
                    keep.append(entry)
            self._delayed = keep
        if not self._delayed:
            return released
        # All-providers-cooldown short-circuit: while every provider
        # is cooling down and the cache is empty, no queued entry can
        # release — _ranked() requires cooldown_ticks <= 0 and the
        # only other release path is a cache hit. Skip the queue scan
        # and the re-ranking passes below so a heartbeat (tick) does
        # not hold the router lock for O(queue) no-op work. Over-age
        # expiry above still runs first, so loud drops are never
        # deferred by this shortcut.
        if not self._cache and self._providers and all(
                p.cooldown_ticks > 0 for p in self._providers.values()):
            return released
        # Fast path: nothing could move, don't re-rank the whole queue
        # on every heartbeat.
        zero_cost_waiting = any(d.request.estimated_cost == 0
                                for d in self._delayed)
        if not self._cache and not any(
                p.cooldown_ticks <= 0
                and (p.quota_remaining > 0 or zero_cost_waiting)
                for p in self._providers.values()):
            return released
        for _pass in range(len(self._delayed) + 1):
            queue = sorted(
                self._delayed,
                key=lambda d: (-self._effective_request(d).urgency, d.seq))
            self._delayed = []
            progressed = False
            idx = 0
            try:
                for idx, entry in enumerate(queue):
                    req = self._effective_request(entry)
                    if not self._can_release(req, entry.request):
                        self._delayed.append(entry)
                        continue
                    receipt = self._route(req, from_delay=True, entry=entry)
                    if receipt.action is not Action.DELAY:
                        released.append(receipt)
                        progressed = True
                    # DELAY receipts already re-enqueued with aging
                    # intact (or dropped loudly).
            except Exception:
                # Never lose unprocessed queue entries to an exception.
                self._delayed.extend(queue[idx + 1:])
                raise
            if not progressed or not self._delayed:
                break
        return released

    def replenish(self, provider_name: str, quota: float) -> list[Receipt]:
        """Quota/idle capacity returns: release queued work into it,
        most urgent first. Returns one receipt per released request."""
        with self._lock:
            provider = self._provider_or_raise(provider_name)
            _check_number("quota", quota, 0.0, _MAX_QUOTA)
            provider.quota_remaining = min(
                provider.quota_capacity, provider.quota_remaining + float(quota))
            if float(quota) > 0:
                provider.cooldown_ticks = 0
            return self._release_delayed()

    def tick(self, ticks: int = 1) -> list[Receipt]:
        """Advance cooldown/cache clocks (caller's heartbeat) and
        release any queued work the freed capacity can now take."""
        with self._lock:
            _check_int("ticks", ticks, 0, _MAX_TICKS)
            self._clock += ticks
            for p in self._providers.values():
                p.cooldown_ticks = max(0, p.cooldown_ticks - ticks)
            if self._config.cache_ttl_ticks is not None:
                expired = [k for k, e in self._cache.items()
                           if self._cache_expired(e)]
                for k in expired:
                    del self._cache[k]
            return self._release_delayed()

    # -- introspection ---------------------------------------------------------

    def receipts_jsonl(self) -> str:
        with self._lock:
            return "\n".join(
                json.dumps(r.to_dict(), sort_keys=True, allow_nan=False)
                for r in self._receipts)

    def status(self) -> dict:
        with self._lock:
            return {
                "energy": round(self._energy, 4),
                "cache_entries": len(self._cache),
                "delayed": [d.request.id for d in self._delayed],
                "receipts": len(self._receipts),
                "receipts_total": self._seq,
                "receipt_anchor_seq": self._anchor_seq,
                "receipt_anchor_hash": self._anchor_hash,
                "providers": {
                    n: {
                        "quota_remaining": round(p.quota_remaining, 4),
                        "quota_fraction": round(p.quota_fraction, 4),
                        "cooldown_ticks": p.cooldown_ticks,
                        "available": p.available,
                    }
                    for n, p in self._providers.items()
                },
            }
