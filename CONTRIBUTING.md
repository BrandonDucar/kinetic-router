# Contributing to Kinetic Router

Thanks for helping make the router harder to break.

## Ground rules

- **Zero runtime dependencies.** Stdlib only, Python 3.10+. A change
  that needs a third-party package needs a very good reason.
- **Every decision emits a receipt.** New code paths that route, delay,
  absorb, or drop work must emit exactly one receipt, and the
  hash chain plus energy continuity must still verify.
- **Fail closed.** Invalid input raises a typed error; nothing is
  silently clamped, coerced, or routed around a budget/quota fence.
- **Bounded state.** Any new collection needs a config bound and a
  loud overflow behavior.
- **Tests for every fix.** A bug fix without a regression test that
  fails before and passes after will be sent back.

## Development

```sh
python3 -m unittest -v          # full suite, no install needed
python3 -m compileall -q .      # syntax check
```

To build a distribution locally (optional):

```sh
python3 -m pip install build
python3 -m build
```

## Pull requests

1. Describe the weakness or feature and the invariant it protects.
2. Keep the diff focused; unrelated refactors in separate PRs.
3. Update `CHANGELOG.md` under an "Unreleased" heading.
4. Note any behavior change explicitly — defaults are contracts.

## Reporting bugs

Include a minimal reproduction: router config, providers, the exact
request sequence, observed receipt(s), and what you expected. Receipt
JSONL (`router.receipts_jsonl()`) is the fastest way to show us what
the router believed happened.
