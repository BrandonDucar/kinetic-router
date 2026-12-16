# Changelog

All notable changes to Kinetic Router are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Preserve original subsidy authority when queued work ages and on its
  subsequent outcomes; allow zero-cost queued work to release at zero quota.
- Round quota and subsidy debits conservatively when floating-point
  precision would otherwise undercharge, and receipt the actual debit.
- Bound pending cache fills by `max_tracked_requests`; evicted pending
  fills are not cached even if they later succeed.
- Add the Python 3.10–3.13 unittest CI matrix and document review gaps.
- Short-circuit the delayed-release scan while every provider is cooling
  down and the cache is empty, so heartbeats no longer hold the router
  lock for O(queue) no-op re-ranking; over-age expiry still runs first.

## [1.0.0] - 2026-12-15

First production-ready release. The routing core was adversarially
hardened from the initial prototype; behavior changes below are
deliberate and breaking relative to the prototype.

### Added
- Immutable, hash-chained receipts (`prev_hash` / `receipt_hash`) and
  `verify_receipts()` to re-derive sequence, hashes, and energy
  continuity. Optional receipt retention (`max_receipts`) keeps the
  chain verifiable from an anchor.
- Thread safety: all public methods serialize on one reentrant lock.
- Bounded everything: delay queue (`max_delayed`, overflow dropped
  loudly on the receipt), LRU cache (`cache_max_entries`,
  `cache_ttl_ticks`), provider count, and idempotency/absorb ledgers
  (`max_tracked_requests`).
- Typed errors: `KineticRouterError`, `ValidationError`,
  `UnknownProviderError`, `DuplicateRequestError` (all `ValueError`
  subclasses where applicable).
- Request-id idempotency: routing the same id twice raises unless
  `allow_duplicate_request_ids` is set.
- Anti-starvation aging for queued work (`delay_aging_per_tick`);
  `tick()` now releases queued work freed by cooldown expiry.
- Packaging: `pyproject.toml`, MIT license, CI workflow.
- Provider-selection mechanisms (local, deterministic versions of
  hosted-marketplace practice): effective price from measured cache
  economics, percentile latency/throughput inputs with soft
  preferences, opt-in seeded exploration share, cache affinity by
  conversation key, hard `max_price_per_unit`, data-policy/ZDR
  eligibility, and tool-call-quality scoring. README documents the
  complement-not-clone positioning vs. OpenRouter.

### Changed
- `max_cost` is a hard budget cap. Over-budget work delays instead of
  routing anyway, unless `allow_over_budget_route=True` is opted into
  (still flagged on the receipt). Fallback routing respects the cap too.
- Cache entries are stored only after `record_success` confirms the
  dispatch (`cache_store_on_success`, default on), are scoped by
  `task_type`, and a hit's saving is capped by the original cost.
- `record_success` / `record_failure` must follow a real dispatch
  (`require_dispatch_for_outcomes`, default on) and each outcome event
  is accepted once per request/provider.
- Energy absorption is capped per request (estimated cost + 429 bonus)
  so repeated events cannot mint unbounded energy.
- A provider must hold enough quota for a request to be ranked;
  insufficient quota queues instead of oversubscribing.
- No-capacity delays no longer mint energy from unperformed work.
- Inputs are validated strictly (finite numbers only — NaN/inf,
  booleans, strings, negatives, and overflow-scale values rejected)
  and copied on entry; caller mutation cannot corrupt router state.
- `Receipt.reasons` is a tuple; `scores`/`quota_after` are read-only
  mappings; `router.receipts` returns a tuple, `router.providers`
  returns snapshot copies, `router.energy` is read-only.

### Fixed
- NaN/inf costs previously routed with NaN scores and poisoned state.
- Negative `actual_cost` previously minted arbitrary energy.
- Subsidy could be deducted before a later delay decision.
- Receipt fields were mutated after emission (fallback absorb amount,
  release annotation), breaking receipt integrity.
- Release attempts that could not move queued work emitted a delay
  receipt on every heartbeat; they now stay queued silently.
- A disabled cache (`cache_max_entries=0`) claimed entries were
  pending/stored.
- Outcomes are bound to the dispatched request fingerprint: fields on
  the outcome request other than `id` are ignored, so inflated/shrunk
  costs or relaxed data policy cannot mint energy or bypass fences.
  Attempts are a state machine (dispatched → success|failure,
  terminal); re-dispatch after queueing starts a fresh attempt.
- Budget-feasible selection: affordable providers are considered
  before delaying or spending subsidy; subsidy-free candidates
  outrank subsidized ones. Hard caps (`max_cost`,
  `max_price_per_unit`) check list price, not expected effective
  price. Cache hits respect the filler's data policy; entry cost is
  the actual amount paid; contradictory `data_collection`+`zdr`
  providers are rejected.
- Aging now moves release thresholds, not just sort order.
  Provably never-releasable work is dropped loudly without burning
  its id or clogging the queue; `max_delay_ticks` expires queued work.
- Receipt verification checks the accounting identity
  (absorbed − applied = energy delta), non-negative amounts/quota,
  and action/provider consistency, and returns False (never raises)
  on tampered values. Energy amounts are stored at full precision.
- Inputs are normalized (each field read once into plain coerced
  values) so subclass properties cannot change values between
  validation and use. Receipt retention defaults to the newest
  100,000 with an anchor; `replenish(provider, 0)` no longer clears
  cooldowns; zero-cost 429s mint no bonus.
