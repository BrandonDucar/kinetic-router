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
- **Budget and quota fences** — `max_cost` is hard by default;
  providers are never oversubscribed beyond their quota.
- **Energy accounting** — absorption is capped per request, outcomes
  must follow a real dispatch and are bound to the dispatched
  request fingerprint (outcome-request fields other than `id` are
  ignored), and each attempt accepts exactly one terminal outcome,
  so stored capacity cannot be minted from fabricated or mutated
  events within the documented trust model (the caller still reports
  outcomes; a caller lying about its own actual costs is out of
  scope). Tracking ledgers are LRU-bounded (`max_tracked_requests`);
  after eviction an old request id may be routed/absorbed again —
  raise the bound if your idempotency horizon is longer.
- **Cache integrity** — entries are stored only after a confirmed
  success, scoped by task type, carry the filler's data policy
  (hits enforce it), are priced at the actual amount paid,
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
- **Resource bounds** — queue, cache, provider count, and tracking
  ledgers are all bounded by config; overflow is explicit on the
  receipt, never silent growth.
- **Thread safety** — public methods serialize on one lock.

Out of scope: caller-side credential handling, provider API security,
persistence/distributed-state consistency, and the truthfulness of
caller-reported costs and outcomes.
