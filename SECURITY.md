# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 1.x | ✅ |
| < 1.0 (prototype) | ❌ |

## Reporting a vulnerability

Please report suspected vulnerabilities privately to the maintainer
rather than opening a public issue, and include a minimal
reproduction. You should receive an acknowledgement within a few
days; fixes for confirmed issues ship in a patch release with a
CHANGELOG entry.

## Security model

Kinetic Router is an in-process decision library. It makes no network
calls, holds no credentials, and executes no caller code. Its security
surface is the integrity of its decisions and receipts:

- **Input validation** — all numeric inputs must be finite and within
  documented bounds; NaN, infinity, booleans-as-numbers, strings, and
  overflow-scale values are rejected with `ValidationError`.
- **Budget and quota fences** — `max_cost` bounds each list-price
  estimate by default, subject to subsidies; actual and cumulative
  retry costs are not enforced. Quota is checked per dispatch.
- **Energy accounting** — absorption is capped per request, outcomes
  are bound to a dispatched request by default, and the caller reports
  outcomes and costs. Credits do not prove actual savings; outcome
  replays across redispatches are not distinguishable. Tracking ledgers
  are LRU-bounded (`max_tracked_requests`);
  after eviction an old request id may be routed/absorbed again —
  raise the bound if your idempotency horizon is longer.
- **Cache integrity** — by default, entries are stored only after a
  caller-reported success, scoped by task type, carry the filler's data
  policy (hits enforce it), are priced at the reported amount paid,
  LRU-bounded, and optionally TTL'd.
- **Receipt integrity** — receipts are immutable and hash-chained;
  `verify_receipts()` detects tampering, reordering, gaps, and
  accounting-identity violations in the retained chain. Hash
  chaining is tamper-evidence, not a signature: an attacker who can
  rewrite the whole chain and the anchor can forge it. Anchor the
  head hash externally if you need stronger guarantees. Quota
  replenishment and clock ticks are operator actions, not routing
  decisions, and emit no receipts; quota snapshots on receipts
  reflect them after the fact.
- **Resource bounds** — queue, cache, pending fills, provider count, and
  tracking ledgers are bounded by config. Queue overflow is receipted;
  cache and ledger eviction is not.
- **Thread safety** — public methods serialize on one lock.

Out of scope: caller-side credential handling, provider API security,
persistence/distributed-state consistency, and the truthfulness of
caller-reported costs and outcomes.

## Adversarial review

Evidence labels below describe the evidence for each finding, not a
claim that the library satisfies the broader DreamNet doctrine.
Observational tests document current limitations, not endorsements.
Until the unresolved high-severity issues are addressed, do not use
this library alone to enforce financial or tenant security boundaries.

### Critical

- **UNKNOWN** — No critical finding established in this review; absence
  of a finding is not proof of absence.

### High

- **RUNTIME-VERIFIED** — `record_failure`, `_absorb`, and `_feasible`:
  a caller-reported 429 creates energy even without verified savings;
  that credit can subsidize later work. Cache hits and reported
  underspend likewise are not independent financial evidence. Fix:
  none; reconciling attributable, independently verified savings and
  reserving spend requires a different accounting/trust model. Proving
  test: `TestReviewEvidence.test_429_banks_unverified_energy`.
- **RUNTIME-VERIFIED** — `_feasible`, `_dispatch`, `record_failure`:
  `max_cost` is checked per estimated attempt. A failed, chargeable
  attempt followed by a fallback can incur more than the job cap;
  failure outcomes do not include actual cost. Fix: none; safely
  reserving and reconciling cumulative charges needs an outcome and
  budget API redesign. Proving test:
  `TestReviewEvidence.test_retry_budget_is_per_attempt`.
- **RUNTIME-VERIFIED** — `_track`, `_route`, `_enqueue`: eviction from
  the bounded seen-ID ledger permits a still-queued ID to be accepted
  again, potentially conflating mandates or outcomes. Fix: none;
  bounded durable idempotency and active-work admission need a
  coordinated lifecycle design. Proving test:
  `TestReviewEvidence.test_evicted_id_can_be_queued_twice`.
- **RUNTIME-VERIFIED** — `_check_outcome`, `_dispatch`: a delayed
  outcome from a prior attempt is indistinguishable from an outcome
  for a redispatch to the same provider and can complete that newer
  attempt. Fix: none; unique attempt tokens must travel through the
  caller's execution and outcome APIs. Proving test:
  `TestReviewEvidence.test_late_outcome_can_finish_new_attempt`.
- **RUNTIME-VERIFIED** — `_route`, `_store_cache`: cache identity is only
  `(task_type, cache_key)` and provider data-policy flags. There is no
  tenant, principal, mandate, input digest, or revocation binding; two
  callers reusing a key can receive the same cache decision across an
  authority boundary. The library stores metadata, not answers. Fix:
  none; authenticated identity, content binding, and freshness need a
  caller-integrated cache/authority contract. Proving test:
  `TestReviewEvidence.test_same_cache_key_reused_without_caller_identity`;
  a tenant authorization test requires a tenant API.
- **RUNTIME-VERIFIED** — `_emit`, `verify_receipts`, `replenish`, `tick`:
  self-verification checks hashes and limited accounting, not an
  independent execution, provider bill, policy, or decision proof.
  Hashes can be recomputed by an attacker able to rewrite the chain and
  anchor; operator actions themselves are unreceipted. Fix: none;
  independent signed/externally anchored evidence and operator-action
  receipts require a persistent trust and verifier design. Proving
  tests: `TestReviewEvidence.test_rehashed_receipt_can_rewrite_reasons`
  and `test_operator_actions_emit_no_receipt`.
- **RUNTIME-VERIFIED** — `_effective_request`, `_feasible`, `_dispatch`:
  queue aging previously elevated subsidy authorization, including on
  later fallback. Fix: use original request urgency for subsidy and
  outcome binding while retaining aged scheduling priority. Proving
  tests: `TestAgingAndDeadWork.test_aging_does_not_authorize_subsidy`
  and `test_aged_dispatch_preserves_original_subsidy_authority_on_failure`.
- **RUNTIME-VERIFIED** — `_dispatch`: small quota or energy debits
  could round away or round down at large balances, permitting excess
  work or subsidies. Fix: conservatively round debits down and receipt
  the actual energy deduction. Proving tests:
  `TestQuotaInvariants.test_tiny_debits_do_not_disappear_or_round_down`
  and `test_tiny_subsidy_debits_energy_and_is_receipted`.

### Medium

- **RUNTIME-VERIFIED** — `_dispatch`: the pending-fill bucket for one
  cache key grew without bound despite configured limits. Fix: bound
  all pending fills by `max_tracked_requests`; eviction is a cache
  miss, not an unconfirmed cache hit. Proving test:
  `TestBoundsAndDoS.test_pending_fillers_for_one_key_are_bounded`.
- **RUNTIME-VERIFIED** — `_release_delayed`: its fast path skipped
  zero-cost queued work when all quota balances were zero, even after
  cooldown expired. Fix: consider zero-cost waiters before skipping.
  Proving test:
  `TestAgingAndDeadWork.test_zero_cost_queue_releases_without_positive_quota`.
- **RUNTIME-VERIFIED** — `_enqueue`, `record_failure`, `_release_delayed`:
  a retry queued after failure gets a new enqueue time; there is no
  original absolute deadline or durable queue. Repeated failures can
  extend a job's total lifetime, and starvation freedom under a
  continuous arrival stream is not established. Fix: none; preserving
  original deadlines across attempts requires a request/queue contract.
  Proving test: `TestReviewEvidence.test_retry_resets_queue_age`;
  sustained-load starvation tests are missing.

### Low

- **CODE-VERIFIED** — `RouterConfig` permits explicit
  `cache_store_on_success=False`, `require_dispatch_for_outcomes=False`,
  `allow_duplicate_request_ids=True`, and `allow_over_budget_route=True`.
  These opt-outs weaken the default safeguards and conflict with a
  strictly fail-closed deployment. Fix: none; disabling public options is
  a compatibility and deployment-policy decision. Existing opt-in test:
  `TestBudgetHardening.test_over_budget_opt_in_still_flagged`.
- **CODE-VERIFIED** — README previously described the price ceiling as
  effective price, while `_ranked` uses list price; it also described
  modeled energy as no minting. Fix: correct those descriptions and
  distinguish reported costs from verified savings. Proving test:
  `TestBudgetFeasibleSelection.test_hard_caps_use_list_price_not_effective`.

### Missing pieces and untested invariants

- **CODE-VERIFIED** — There is no network execution, actual answer
  cache, independent cost measurement, durable queue, cross-process
  lock, signed receipt, or externally anchored ledger. Providers and
  their capabilities are caller-supplied assertions, not verified facts.
- **CODE-VERIFIED** — Cache TTL and delay expiry are optional tick-based
  settings, not wall-clock deadlines; there is no clock-skew handling,
  mandate expiration, cancellation, or revocation.
- **CODE-VERIFIED** — Receipts omit full request authority, input
  provenance, actual failed-attempt cost, and pre-action quota, so an
  external verifier cannot re-derive all policy and budget decisions.
- **UNKNOWN** — Provider billing accuracy, distributed races, crash
  recovery, cross-tenant isolation, queue starvation under sustained
  load, and independent economic savings have not been runtime- or
  externally verified. Existing fuzz/concurrency tests cover only
  in-process invariants.
- **DECLARED** — README and package metadata describe production
  stability and business value; these declarations are not evidence of
  deployment, customers, compliance, or realized savings.

### Monetization opportunities

- **PROPOSED** — Near term: sell integration and support to teams
  operating multi-provider gateways, for configuring and testing local
  policy decisions. First demonstrate correct integration, bounded
  operation, and independent evaluation against a baseline.
- **PROPOSED** — Near term: sell an audit/observability service to
  platform or finance teams for independently reconciled routing and
  spend reports. First obtain trustworthy provider billing evidence,
  immutable external anchors, and verifiable attribution.
- **PROPOSED** — Speculative: offer a managed durable routing and
  queue service to AI platform operators, paid for verified uptime or
  cost improvements. First prove tenant isolation, cumulative budget
  enforcement, durable deadlines, provider reconciliation, and
  independently measured outcomes in real deployments.
