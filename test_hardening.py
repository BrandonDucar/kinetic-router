"""Adversarial hardening tests. Run: python3 -m unittest -v"""

import dataclasses
import math
import threading
import unittest

from kinetic_router import (
    Action,
    DuplicateRequestError,
    KineticRouter,
    Provider,
    Request,
    RouterConfig,
    UnknownProviderError,
    ValidationError,
)

NAN = float("nan")
INF = float("inf")


def one(**kw):
    return KineticRouter([Provider("p", **kw)])


class TestNumericValidation(unittest.TestCase):
    def test_nan_inf_rejected_everywhere(self):
        for bad in (NAN, INF, -INF):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    one().route(Request("a", estimated_cost=bad))
                with self.assertRaises(ValidationError):
                    one().route(Request("a", urgency=bad))
                with self.assertRaises(ValidationError):
                    one().route(Request("a", max_cost=bad))
                with self.assertRaises(ValidationError):
                    KineticRouter([Provider("p", cost_multiplier=bad)])
                with self.assertRaises(ValidationError):
                    KineticRouter([Provider("p", latency=bad)])
                with self.assertRaises(ValidationError):
                    KineticRouter([Provider("p", quota_remaining=bad)])
                with self.assertRaises(ValidationError):
                    KineticRouter([Provider("p")], initial_energy=bad)
                with self.assertRaises(ValidationError):
                    KineticRouter([Provider("p")],
                                  config=RouterConfig(max_energy=bad))
                r = one()
                r.route(Request("a", estimated_cost=1))
                with self.assertRaises(ValidationError):
                    r.record_success(Request("a"), "p", actual_cost=bad)
                with self.assertRaises(ValidationError):
                    r.replenish("p", bad)

    def test_negative_and_wrong_types_rejected(self):
        r = one()
        for req in (Request("a", estimated_cost=-1),
                    Request("a", urgency=-0.1),
                    Request("a", urgency="high"),
                    Request("a", urgency=True),
                    Request("a", estimated_cost="10"),
                    Request(123),
                    Request("a", cache_key=["unhashable"]),
                    Request("a\nb"),
                    Request("x" * 129),
                    Request("a", task_type=""),
                    Request("a", max_cost=-5)):
            with self.subTest(req=req):
                with self.assertRaises(ValidationError):
                    r.route(req)
        with self.assertRaises(ValidationError):
            r.route("not-a-request")
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", quota_capacity=10, quota_remaining=11)])
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", cooldown_ticks=-1)])
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", cooldown_ticks=1.5)])
        with self.assertRaises(ValidationError):
            KineticRouter("not-a-list")
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p")], initial_energy=-1)

    def test_config_validated(self):
        for cfg in (RouterConfig(cache_threshold=2),
                    RouterConfig(failure_absorb_rate=-1),
                    RouterConfig(max_energy=-5),
                    RouterConfig(max_delayed=-1),
                    RouterConfig(cooldown_ticks_on_429=-1),
                    RouterConfig(allow_over_budget_route="yes"),
                    RouterConfig(cache_ttl_ticks=-1),
                    RouterConfig(max_receipts=0)):
            with self.subTest(cfg=cfg):
                with self.assertRaises(ValidationError):
                    KineticRouter([Provider("p")], config=cfg)

    def test_status_and_tick_validated(self):
        r = one()
        r.route(Request("a", estimated_cost=1))
        for bad in ("429", 429.0, True, 99, 600):
            with self.subTest(status=bad):
                with self.assertRaises(ValidationError):
                    r.record_failure(Request("a"), "p", status=bad)
        for bad in (-1, 1.5, "3", True):
            with self.subTest(ticks=bad):
                with self.assertRaises(ValidationError):
                    r.tick(bad)

    def test_huge_values_cannot_overflow(self):
        with self.assertRaises(ValidationError):
            one().route(Request("a", estimated_cost=1e308))
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", cost_multiplier=1e308)])


class TestEnergyInvariants(unittest.TestCase):
    def test_negative_actual_cost_cannot_mint(self):
        r = one()
        r.route(Request("a", estimated_cost=10))
        with self.assertRaises(ValidationError):
            r.record_success(Request("a", estimated_cost=10), "p", actual_cost=-100)
        self.assertEqual(r.energy, 0.0)

    def test_outcome_without_dispatch_rejected(self):
        r = one()
        with self.assertRaises(ValidationError):
            r.record_success(Request("ghost", estimated_cost=10), "p", actual_cost=0)
        with self.assertRaises(ValidationError):
            r.record_failure(Request("ghost", estimated_cost=10), "p", status=429)
        self.assertEqual(r.energy, 0.0)

    def test_duplicate_outcome_events_rejected(self):
        r = KineticRouter([Provider("a"), Provider("b")])
        req = Request("x", urgency=0.1, estimated_cost=5)
        first = r.route(req)
        r.record_failure(req, first.provider, status=500)
        with self.assertRaises(ValidationError):
            r.record_failure(req, first.provider, status=500)

    def test_per_request_absorb_cap(self):
        # Failure absorb + success underspend on the same request cannot
        # exceed estimated_cost + 429 bonus in total.
        r = KineticRouter([Provider("a", cost_multiplier=1.0),
                           Provider("b", cost_multiplier=1.0)])
        req = Request("x", urgency=0.5, estimated_cost=10)
        first = r.route(req)
        fb = r.record_failure(req, first.provider, status=429)
        r.record_success(req, fb.provider, actual_cost=0)
        self.assertLessEqual(r.energy, 11.0)

    def test_cache_hit_saving_capped_by_original_cost(self):
        r = one()
        r.route(Request("a", estimated_cost=5, cache_key="k", cacheability=1.0))
        r.record_success(Request("a", estimated_cost=5, cache_key="k",
                                 cacheability=1.0), "p", actual_cost=5)
        hit = r.route(Request("b", estimated_cost=10_000, cache_key="k",
                              cacheability=1.0))
        self.assertEqual(hit.action, Action.CACHE)
        self.assertEqual(hit.energy_absorbed, 5.0)  # not 10,000

    def test_energy_never_negative_or_over_cap(self):
        r = KineticRouter([Provider("p", cost_multiplier=2.0)],
                          config=RouterConfig(max_energy=3),
                          initial_energy=3)
        r.route(Request("a", urgency=0.9, estimated_cost=10, max_cost=19))
        self.assertGreaterEqual(r.energy, 0.0)
        self.assertLessEqual(r.energy, 3.0)


class TestQuotaInvariants(unittest.TestCase):
    def test_tiny_debits_do_not_disappear_or_round_down(self):
        r = KineticRouter([Provider("p", quota_capacity=1e15,
                                    quota_remaining=1e15)])
        before = r.providers["p"].quota_remaining
        r.route(Request("tiny", urgency=1, estimated_cost=0.01))
        after = r.providers["p"].quota_remaining
        self.assertGreaterEqual(before - after, 0.01)
        r.route(Request("fraction", urgency=1, estimated_cost=0.3))
        self.assertGreaterEqual(after - r.providers["p"].quota_remaining, 0.3)

    def test_tiny_subsidy_debits_energy_and_is_receipted(self):
        r = KineticRouter([Provider("p")],
                          config=RouterConfig(max_energy=1e15),
                          initial_energy=1e15)
        receipt = r.route(Request("tiny", urgency=1, estimated_cost=0.01,
                                  max_cost=0))
        self.assertGreaterEqual(1e15 - r.energy, 0.01)
        self.assertEqual(receipt.energy_applied, 1e15 - r.energy)
        self.assertTrue(r.verify_receipts())

    def test_insufficient_quota_does_not_oversubscribe(self):
        r = KineticRouter([Provider("p", quota_capacity=100, quota_remaining=3)])
        receipt = r.route(Request("a", estimated_cost=10))
        self.assertEqual(receipt.action, Action.DELAY)
        self.assertEqual(r.providers["p"].quota_remaining, 3)

    def test_quota_never_negative_under_load(self):
        r = KineticRouter([Provider("p", quota_capacity=50, quota_remaining=50)])
        for i in range(20):
            r.route(Request(f"r{i}", estimated_cost=10))
        self.assertEqual(r.providers["p"].quota_remaining, 0)
        self.assertEqual(len(r.delayed), 15)


class TestCachePoisoning(unittest.TestCase):
    def test_failed_dispatch_never_enters_cache(self):
        r = KineticRouter([Provider("a"), Provider("b")])
        req = Request("x", urgency=0.1, estimated_cost=5,
                      cache_key="k", cacheability=1.0)
        first = r.route(req)
        r.record_failure(req, first.provider, status=500)
        # Fallback dispatch is pending too; a fresh request must not
        # be served the unconfirmed answer.
        nxt = r.route(Request("y", estimated_cost=5, cache_key="k",
                              cacheability=1.0))
        self.assertNotEqual(nxt.action, Action.CACHE)

    def test_cache_scoped_by_task_type(self):
        r = one()
        r.route(Request("a", task_type="shells", estimated_cost=5,
                        cache_key="k", cacheability=1.0))
        r.record_success(Request("a", task_type="shells", estimated_cost=5,
                                 cache_key="k", cacheability=1.0),
                         "p", actual_cost=5)
        other = r.route(Request("b", task_type="billing", estimated_cost=5,
                                cache_key="k", cacheability=1.0))
        self.assertEqual(other.action, Action.ROUTE)

    def test_cache_lru_bounded_and_ttl(self):
        r = KineticRouter([Provider("p", quota_capacity=10_000,
                                    quota_remaining=10_000)],
                          config=RouterConfig(cache_max_entries=2,
                                              cache_ttl_ticks=2))
        for i in range(5):
            r.route(Request(f"r{i}", estimated_cost=1, cache_key=f"k{i}",
                            cacheability=1.0))
            r.record_success(Request(f"r{i}", estimated_cost=1,
                                     cache_key=f"k{i}", cacheability=1.0),
                             "p", actual_cost=1)
        self.assertLessEqual(r.status()["cache_entries"], 2)
        r.tick(3)
        self.assertEqual(r.status()["cache_entries"], 0)


class TestBoundsAndDoS(unittest.TestCase):
    def test_pending_fillers_for_one_key_are_bounded(self):
        r = KineticRouter([Provider("p")],
                          config=RouterConfig(max_tracked_requests=2,
                                              cache_max_entries=1))
        for i in range(5):
            r.route(Request(str(i), cache_key="same", cacheability=1))
        self.assertLessEqual(len(r._pending_cache), 2)

    def test_delay_queue_bounded_and_drop_is_loud(self):
        r = KineticRouter([Provider("dry", quota_remaining=0)],
                          config=RouterConfig(max_delayed=3))
        receipts = [r.route(Request(f"r{i}", estimated_cost=1))
                    for i in range(5)]
        self.assertEqual(len(r.delayed), 3)
        self.assertIn("queue_full_dropped", receipts[-1].reasons)
        self.assertTrue(r.verify_receipts())

    def test_provider_count_bounded(self):
        with self.assertRaises(ValidationError):
            KineticRouter([Provider(f"p{i}") for i in range(5)],
                          config=RouterConfig(max_providers=3))

    def test_receipt_retention_keeps_chain_verifiable(self):
        r = KineticRouter([Provider("p", quota_capacity=10_000,
                                    quota_remaining=10_000)],
                          config=RouterConfig(max_receipts=5))
        for i in range(12):
            r.route(Request(f"r{i}", estimated_cost=1))
        self.assertEqual(len(r.receipts), 5)
        self.assertEqual(r.status()["receipts_total"], 12)
        self.assertTrue(r.verify_receipts())


class TestReceiptIntegrity(unittest.TestCase):
    def test_receipts_immutable_and_hash_chained(self):
        r = one()
        receipt = r.route(Request("a", estimated_cost=1))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            receipt.energy_after = 999
        with self.assertRaises(TypeError):
            receipt.scores["p"] = 0
        self.assertTrue(receipt.receipt_hash)
        self.assertEqual(receipt.receipt_hash, receipt.compute_hash())
        self.assertTrue(r.verify_receipts())

    def test_tampered_receipt_breaks_verification(self):
        r = one()
        r.route(Request("a", estimated_cost=1))
        r.route(Request("b", estimated_cost=1))
        forged = dataclasses.replace(r.receipts[0], energy_after=500.0)
        r._receipts[0] = forged  # simulate stored-record tampering
        self.assertFalse(r.verify_receipts())


class TestIdempotencyAndIsolation(unittest.TestCase):
    def test_duplicate_request_id_rejected(self):
        r = one()
        r.route(Request("a", estimated_cost=1))
        with self.assertRaises(DuplicateRequestError):
            r.route(Request("a", estimated_cost=1))

    def test_inputs_copied_mutation_isolated(self):
        provider = Provider("p", quota_capacity=100, quota_remaining=100)
        cfg = RouterConfig()
        r = KineticRouter([provider], config=cfg)
        provider.quota_remaining = 0       # caller mutates after handover
        cfg.max_energy = 0
        receipt = r.route(Request("a", estimated_cost=1))
        self.assertEqual(receipt.action, Action.ROUTE)
        snapshot = r.providers["p"]
        snapshot.quota_remaining = 0       # snapshot mutation is inert
        self.assertEqual(r.route(Request("b", estimated_cost=1)).action,
                         Action.ROUTE)

    def test_queued_request_mutation_isolated(self):
        r = KineticRouter([Provider("dry", quota_capacity=100,
                                    quota_remaining=0)])
        req = Request("a", urgency=0.1, estimated_cost=5)
        r.route(req)
        req.estimated_cost = 10_000        # mutate after queueing
        released = r.replenish("dry", quota=100)
        self.assertEqual(len(released), 1)
        self.assertEqual(released[0].estimated_cost, 5.0)

    def test_unknown_provider_typed_error(self):
        r = one()
        with self.assertRaises(UnknownProviderError):
            r.replenish("nope", 1)
        with self.assertRaises(UnknownProviderError):
            r.record_success(Request("a"), "nope", actual_cost=1)


class TestBudgetHardening(unittest.TestCase):
    def test_fallback_respects_hard_budget(self):
        r = KineticRouter([Provider("cheap", cost_multiplier=1.0, latency=4.0),
                           Provider("pricey", cost_multiplier=10.0, latency=0.5)])
        req = Request("a", urgency=0.1, estimated_cost=10, max_cost=15)
        first = r.route(req)
        self.assertEqual(first.provider, "cheap")
        receipt = r.record_failure(req, "cheap", status=500)
        self.assertEqual(receipt.action, Action.ABSORB)  # queued, not bust
        self.assertIn("fallback_over_budget", receipt.reasons)

    def test_over_budget_opt_in_still_flagged(self):
        r = KineticRouter([Provider("p", cost_multiplier=2.0)],
                          config=RouterConfig(allow_over_budget_route=True))
        receipt = r.route(Request("a", urgency=0.9, estimated_cost=10,
                                  max_cost=5))
        self.assertEqual(receipt.action, Action.ROUTE)
        self.assertIn("over_budget_routed_anyway_opt_in", receipt.reasons)


class TestConcurrency(unittest.TestCase):
    def test_concurrent_routes_preserve_invariants(self):
        r = KineticRouter([Provider("p", quota_capacity=1000,
                                    quota_remaining=1000)])
        errors = []

        def worker(n):
            try:
                for i in range(50):
                    r.route(Request(f"t{n}-{i}", estimated_cost=10))
            except Exception as exc:  # noqa: BLE001 - collected for assert
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,))
                   for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # 400 requests x 10 quota, capacity 1000: exactly 100 dispatched.
        self.assertEqual(r.providers["p"].quota_remaining, 0)
        self.assertEqual(len(r.delayed), 300)
        seqs = [x.seq for x in r.receipts]
        self.assertEqual(seqs, list(range(1, 401)))
        self.assertTrue(r.verify_receipts())
        self.assertTrue(math.isfinite(r.energy))


class TestReleaseSemantics(unittest.TestCase):
    def test_tick_releases_after_cooldown(self):
        r = KineticRouter([Provider("only", quota_capacity=100,
                                    quota_remaining=100)])
        req = Request("a", estimated_cost=5)
        r.route(req)
        r.record_failure(req, "only", status=500)
        self.assertEqual(len(r.delayed), 1)
        released = r.tick(1)
        self.assertEqual([x.request_id for x in released], ["a"])
        self.assertIn("released_from_delay", released[0].reasons)
        self.assertTrue(r.verify_receipts())

    def test_aging_prevents_starvation(self):
        r = KineticRouter([Provider("p", quota_capacity=10, quota_remaining=0)],
                          config=RouterConfig(delay_aging_per_tick=0.5))
        r.route(Request("old-low", urgency=0.1, estimated_cost=5))
        r.tick(2)  # old-low effective urgency now 1.0
        r.route(Request("new-mid", urgency=0.6, estimated_cost=5))
        released = r.replenish("p", quota=5)  # only one fits
        self.assertEqual([x.request_id for x in released], ["old-low"])


if __name__ == "__main__":
    unittest.main()


class TestFuzzInvariants(unittest.TestCase):
    def test_seeded_random_operations_preserve_invariants(self):
        import random
        rng = random.Random(7)
        for trial in range(10):
            providers = [
                Provider(f"p{i}", cost_multiplier=rng.choice([0.1, 0.5, 1, 2, 10]),
                         latency=rng.choice([0.5, 1, 4]), quota_capacity=200,
                         quota_remaining=rng.choice([0, 20, 200]),
                         reliability=rng.random(), cache_hit_rate=rng.random(),
                         cache_discount=rng.random(),
                         data_collection=(dc := rng.random() < 0.3),
                         zdr=not dc and rng.random() < 0.3)
                for i in range(4)]
            r = KineticRouter(
                providers,
                config=RouterConfig(max_delayed=50, cache_max_entries=20,
                                    exploration_rate=0.2,
                                    exploration_seed=trial),
                initial_energy=20)
            dispatched = {}
            for i in range(200):
                req = Request(
                    f"t{trial}-{i}", urgency=rng.random(),
                    estimated_cost=rng.choice([0, 1, 5, 20]),
                    cache_key=rng.choice([None, "k1", "k2"]),
                    cacheability=rng.random(),
                    max_cost=rng.choice([None, 3, 50]),
                    data_policy=rng.choice(["allow", "deny", "zdr"]),
                    affinity_key=rng.choice([None, "c1", "c2"]),
                    requires_tools=rng.random() < 0.3)
                rec = r.route(req)
                if rec.provider:
                    dispatched[req.id] = (req, rec.provider)
                if dispatched and rng.random() < 0.4:
                    rid, (q, prov) = rng.choice(list(dispatched.items()))
                    try:
                        if rng.random() < 0.5:
                            rec = r.record_failure(
                                q, prov, status=rng.choice([429, 500, None]))
                            if rec.provider:
                                dispatched[rid] = (q, rec.provider)
                            else:
                                dispatched.pop(rid, None)
                        else:
                            r.record_success(
                                q, prov,
                                actual_cost=rng.choice([0, 1, 5, 100]))
                            dispatched.pop(rid, None)
                    except ValidationError:
                        dispatched.pop(rid, None)
                if rng.random() < 0.1:
                    r.tick(rng.choice([0, 1, 3]))
                if rng.random() < 0.1:
                    r.replenish(rng.choice([p.name for p in providers]),
                                rng.choice([0, 10, 100]))
                self.assertTrue(0 <= r.energy <= 1000)
                self.assertTrue(all(p.quota_remaining >= 0
                                    for p in r.providers.values()))
                self.assertLessEqual(len(r.delayed), 50)
            self.assertTrue(r.verify_receipts())


class TestCooldownShortCircuit(unittest.TestCase):
    """Heartbeat must not scan/re-rank the queue while every provider
    is cooling down and the cache is empty (nothing can release:
    _ranked requires cooldown_ticks <= 0, cache hits need a cache).
    Expiry of over-age queued work must still fire in that state.
    (Failure status 500 is used to cool providers down: a 429 also
    drains provider quota to zero by design, which would confound
    the release assertions.)"""

    def _cooling_router(self, **config_kw):
        config_kw.setdefault("cooldown_ticks_on_failure", 3)
        r = KineticRouter(
            [Provider("only", quota_capacity=100, quota_remaining=100)],
            config=RouterConfig(**config_kw))
        req = Request("a", estimated_cost=5)
        r.route(req)
        r.record_failure(req, "only", status=500)  # cooldown 3, queued
        self.assertEqual(len(r.delayed), 1)
        return r

    def test_no_release_scan_while_all_providers_cool_down(self):
        from unittest import mock
        r = self._cooling_router()
        with mock.patch.object(KineticRouter, "_can_release",
                               side_effect=AssertionError("queue scanned")):
            released = r.tick(1)  # cooldown 3 -> 2: still cooling
        self.assertEqual(released, [])
        self.assertEqual(len(r.delayed), 1)

    def test_release_resumes_when_cooldown_lifts(self):
        r = self._cooling_router()
        self.assertEqual(r.tick(1), [])
        self.assertEqual(r.tick(1), [])
        released = r.tick(1)  # cooldown reaches 0
        self.assertEqual([x.request_id for x in released], ["a"])
        self.assertTrue(r.verify_receipts())

    def test_expiry_still_fires_during_full_cooldown(self):
        r = self._cooling_router(max_delay_ticks=0)
        r.tick(1)  # still cooling, but the queued entry is over-age
        self.assertEqual(len(r.delayed), 0)
        self.assertIn("delayed_expired", r.receipts[-1].reasons)
        self.assertTrue(r.verify_receipts())

    def test_cache_hit_still_releases_during_full_cooldown(self):
        # Cache non-empty disables the short-circuit: a queued request
        # with a matching cache entry must release even while every
        # provider is cooling down. (stuck is price-capped so the
        # expensive provider can never route it — only the cache can
        # release it; exp starts dry so stuck's failure queues instead
        # of falling back.)
        r = KineticRouter(
            [Provider("cheap", cost_multiplier=1.0, quota_capacity=100,
                      quota_remaining=100),
             Provider("exp", cost_multiplier=5.0, quota_capacity=100,
                      quota_remaining=0)],
            config=RouterConfig(cooldown_ticks_on_failure=3,
                                cache_threshold=0.5))
        stuck = Request("stuck", estimated_cost=5, cache_key="k",
                        cacheability=1.0, max_price_per_unit=2.0)
        r.route(stuck)  # dispatches on cheap (cache still empty)
        r.record_failure(stuck, "cheap", status=500)  # queued, cheap cools
        r.replenish("exp", quota=100)  # exp funded; stuck still unroutable
        warm = Request("warm", estimated_cost=5, cache_key="k",
                       cacheability=1.0)
        r.route(warm)  # cheap cooling -> dispatches on exp
        r.record_success(warm, "exp", actual_cost=5)  # fills cache "k"
        third = Request("third", estimated_cost=5)
        r.route(third)  # dispatches on exp
        r.record_failure(third, "exp", status=500)  # queued, exp cools
        self.assertEqual(len(r.delayed), 2)
        released = r.tick(1)  # both providers still cooling down
        self.assertEqual([x.request_id for x in released], ["stuck"])
        self.assertEqual([d.id for d in r.delayed], ["third"])
        self.assertTrue(r.verify_receipts())
