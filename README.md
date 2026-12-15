# Kinetic Router

**Absorb hits, store capacity, redistribute it.**

Kinetic Router is a dependency-free Python library for routing work
across capacity pools — LLM providers, APIs, channels, agents — that
treats rate limits, failures, expensive requests, and idle quota as
energy to store and redeploy, not losses to eat.

- A **cache hit** banks its saving as stored energy.
- A **429 or failure** cools the provider down, banks energy, and
  redistributes the request to a fallback within budget.
- **Underspend** on success is absorbed as idle capacity.
- **No capacity** queues work (bounded, anti-starvation aging) and
  releases it most-urgent-first when quota returns.
- **Urgent over-budget work** can spend stored energy to close the gap;
  `max_cost` otherwise limits each estimated dispatch, not total retry spend.
- **Every decision emits an immutable, hash-chained receipt** —
  sequence, action, provider, reason codes, scores, energy
  applied/absorbed, energy before/after, quota snapshot — that a
  challenger can re-derive and verify with `verify_receipts()`.

No network calls, no credentials, no third-party dependencies.
Providers are abstract capacity pools; the caller maps them onto real
models, APIs, or agents and reports outcomes back.

## Install

```sh
pip install kinetic-router
```

From source:

```sh
git clone <this-repo> && cd kinetic-router
pip install .
```

Requires Python 3.10+. Zero runtime dependencies.

## Quick start

```python
from kinetic_router import KineticRouter, Provider, Request

router = KineticRouter([
    Provider("cheap-slow", cost_multiplier=0.5, latency=4.0, reliability=0.90),
    Provider("fast-pricey", cost_multiplier=2.0, latency=0.5, reliability=0.99),
])

# Patient work routes cheap; urgent work pays for speed.
r = router.route(Request("job-1", urgency=0.1, estimated_cost=10))
print(r.action, r.provider)          # route cheap-slow

# Cacheable work: the answer enters the cache only after you confirm
# success, so a failed dispatch can never poison it.
router.route(Request("job-2", estimated_cost=10,
                     cache_key="shells", cacheability=0.9))
router.record_success(Request("job-2", estimated_cost=10,
                              cache_key="shells", cacheability=0.9),
                      "cheap-slow", actual_cost=10)

# The repeat is served from cache and the saving is banked as energy.
r = router.route(Request("job-3", estimated_cost=10,
                         cache_key="shells", cacheability=0.9))
print(r.action, router.energy)       # cache 10.0

# A 429 is absorbed: provider cools down, energy is banked, the
# request is redistributed to a fallback within budget.
router.route(Request("job-4", urgency=1.0, estimated_cost=1))
r = router.record_failure(Request("job-4", urgency=1.0, estimated_cost=1),
                          "fast-pricey", status=429)
print(r.action, r.provider, r.energy_absorbed)   # fallback cheap-slow 1.5

# Stored energy subsidizes urgent work that would bust its budget.
r = router.route(Request("job-5", urgency=0.9, estimated_cost=10, max_cost=4))
print(r.action, r.energy_applied)    # route 1.0

# Capacity returns: queued work releases, most urgent first.
released = router.replenish("fast-pricey", quota=100)

# Proof: one JSON receipt per decision, chain-verifiable.
assert router.verify_receipts()
print(router.receipts_jsonl())
print(router.status())
```

## How routing scores

Lower is better, per provider that actually holds enough quota:

```
score = estimated_cost × cost_multiplier
      + latency × (0.2 + 2 × urgency)          # urgent work pays for speed
      + (1 − quota_fraction)² × 5              # quota pressure
      + 10 if quota_fraction < 0.15            # protect a hot quota
      + failure_risk × (1 − reliability) × 20  # risky work wants solid providers
```

Ties break by provider name, so routing is deterministic and testable.

Units are yours: `estimated_cost`, `max_cost`, provider quota, and
stored energy share one abstract unit. Quota is debited by
`estimated_cost`; `cost_multiplier` expresses relative price for
scoring and budgets.

## Safety properties

- **Strict validation** — NaN/inf, booleans-as-numbers, strings,
  negatives, and overflow-scale values raise `ValidationError`.
- **Per-dispatch fences** — list-price estimates and quota are checked
  before dispatch; subsidies and over-budget opt-ins are receipted.
  Actual costs and cumulative retry spending are not enforced.
- **Bounded modeled energy** — absorption is capped per request, outcomes
  must follow a real dispatch and are bound to the dispatched
  request (mutated outcome fields are ignored), each attempt takes
  one terminal outcome, duplicate request ids are rejected, and
  cache savings are capped by the caller-reported filler cost. These
  credits are not independently verified savings; see [SECURITY.md](SECURITY.md).
- **Bounded state** — delay queue, cache (LRU + optional TTL),
  provider count, tracking ledgers, and optional receipt retention
  all have config bounds; overflow is loud, never silent growth.
- **Thread-safe** — public methods serialize on one lock; quota,
  energy, queue, and receipt-sequence invariants hold concurrently.
- **Mutation-isolated** — inputs are copied on entry; receipts are
  frozen with read-only mappings.

See [SECURITY.md](SECURITY.md) for the full model and its limits.

## API

- `KineticRouter(providers, config=None, initial_energy=0.0)`
- `route(request) -> Receipt` — cache / route / delay decision.
- `record_failure(request, provider, status=None) -> Receipt` — absorb
  a 429/failure, cool the provider down, fall back or queue.
- `record_success(request, provider, actual_cost) -> Receipt` — absorb
  underspend, confirm pending cache entries.
- `replenish(provider, quota) -> list[Receipt]` — restore quota, clear
  cooldown, release delayed work.
- `tick(n=1) -> list[Receipt]` — advance cooldown/cache clocks and
  release whatever the freed capacity can take.
- `verify_receipts() -> bool`, `receipts_jsonl() -> str`,
  `status() -> dict`.

`Request`: `id` (idempotency key), `task_type`, `urgency` (0–1),
`estimated_cost`, `cache_key`, `cacheability` (0–1), `failure_risk`
(0–1), `max_cost` (per-dispatch estimate cap), plus provider-selection preferences:
`preferred_max_latency`, `preferred_min_throughput` (soft),
`max_price_per_unit` (hard), `data_policy` (`allow`/`deny`/`zdr`),
`requires_tools`, `affinity_key`.

`Provider`: `name`, `cost_multiplier`, `latency`, `quota_capacity`,
`quota_remaining`, `reliability` (0–1), `cooldown_ticks`.

`RouterConfig` tunes thresholds (cache, delay, quota pressure,
subsidy, absorb rates, cooldowns, max energy) and the hardening
bounds/opt-ins described above. Every field is validated.

## Kinetic Router vs. OpenRouter: complement, not clone

[OpenRouter](https://openrouter.ai/docs/guides/routing/provider-selection)
is a hosted model marketplace. Per its provider-routing docs, default
routing picks a provider for a model by measured **effective price**
(real cache hit rate and token mix, not list price), **throughput**,
**time to first token**, **429 rate**, **reliability**, and **tool-call
quality**. Providers near the best share traffic in weighted shares,
providers far behind still get a small exploration share, bad actors
are cut off until they recover, retries re-pick from remaining
providers, and follow-ups stick to the provider whose prompt cache is
warm. Requests can also set provider order/only/ignore, fallbacks,
sort by price/throughput/latency, percentile latency/throughput
preferences, `max_price`, data-collection/ZDR restrictions,
quantization filters, and BYOK keys.

Kinetic Router does not compete with that. It is the **local policy
layer above any capacity pools** — and OpenRouter is one pool you can
put under it, next to direct provider subscriptions, local models,
agent fleets, or non-model capacity entirely:

| Concern | OpenRouter (hosted marketplace) | Kinetic Router (local policy layer) |
|---|---|---|
| Scope | Providers serving a model, inside OpenRouter | Any pools you own: OpenRouter, direct subscriptions, local, agents |
| Decision | Which endpoint serves this request now | Route, serve from cache, delay/queue, fall back, or subsidize |
| Time horizon | Per request, measured over recent minutes | Across requests: queue aging, cooldowns, stored-energy bank |
| Budget | `max_price` per token/request | Hard `max_cost` per job, cross-subscription quota, energy subsidies |
| Urgency | Latency/throughput preferences | Explicit urgency drives speed-vs-price, delay, and subsidy |
| Accountability | Provider stats and request logs | Immutable hash-chained receipt for every decision, verifiable offline |
| Mandate | Account/request provider preferences | Caller policy: data policy, tool quality, affinity, exploration — enforced locally before any call |

Use OpenRouter when you want the best endpoint for a model right now.
Put Kinetic Router above it when the question is bigger: *should this
work run now, from cache, later, on a different subscription, or not
until capacity returns — and can we prove why?*

### Mechanisms adopted from provider-selection practice

Lightweight, local, deterministic versions of the same ideas:

- **Effective price** — `Provider.cache_hit_rate` × `cache_discount`
  adjust list price to what a typical request actually costs;
  scoring and budgets use `effective_multiplier`.
- **Percentile inputs** — `latency_p50/p90`, `throughput_p50/p90`;
  urgent work is scored on tail latency, patient work on the median.
  `preferred_max_latency` / `preferred_min_throughput` deprioritize
  (soft), never exclude.
- **Exploration share** — opt-in `exploration_rate` sends a seeded,
  deterministic share of routes to near-best providers
  (`exploration_band`) so recovering providers get noticed; flagged
  `exploration` on the receipt. Off by default.
- **Cache affinity** — `Request.affinity_key` (e.g. conversation id)
  sticks follow-ups to the warm provider via `affinity_bonus`.
- **Max price** — `Request.max_price_per_unit` is an eligibility
  ceiling on list price. `max_cost` limits each estimated dispatch,
  not cumulative spending across retries.
- **Data-policy eligibility** — `Request.data_policy` of `deny`
  excludes `data_collection` providers; `zdr` requires
  zero-data-retention endpoints. Hard filter, queues rather than leaks.
- **Tool-call quality** — `requires_tools` scores providers by
  measured `tool_call_quality`.

```python
# OpenRouter as one pool among several you already pay for:
router = KineticRouter([
    Provider("openrouter", cost_multiplier=1.0, latency=1.0,
             quota_capacity=500, quota_remaining=500,
             cache_hit_rate=0.6, cache_discount=0.75, zdr=True),
    Provider("direct-subscription", cost_multiplier=0.4, latency=2.0,
             quota_capacity=100, quota_remaining=100),
    Provider("local-model", cost_multiplier=0.05, latency=6.0,
             quota_capacity=1000, quota_remaining=1000),
])
# Patient cacheable work burns local quota first; urgent private work
# can draw on stored energy and ZDR capacity; every choice is receipted.
```

## Why teams pay for this layer

Multi-provider AI stacks lose money in the seams: 429s dropped on the
floor, premium models answering cacheable questions, quota expiring
unused while urgent work queues, and no auditable record of why a
request went where it went. Kinetic Router is the small, embeddable
core that closes those seams — and its receipts give finance,
support, and compliance a per-decision paper trail. The library is
MIT-licensed for commercial use; hosted routing, persistence,
distributed state, and learned scoring weights bolt on at the caller
layer without changing the receipt contract.

## Metrics to watch

- Cost per completed task
- Spike survival (429s absorbed vs. tasks lost)
- Quota waste recovered (energy absorbed vs. energy applied)
- Receipt verification rate (should always be 100%)

## Development

```sh
python3 -m unittest -v
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and
[CHANGELOG.md](CHANGELOG.md).

## License

MIT — see [LICENSE](LICENSE).
