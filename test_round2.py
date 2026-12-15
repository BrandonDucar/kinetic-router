"""Round-2 adversarial regression tests (independent review findings)."""

import dataclasses
import unittest

from kinetic_router import (
    Action,
    DuplicateRequestError,
    KineticRouter,
    Provider,
    Request,
    RouterConfig,
    ValidationError,
)


class TestOutcomeBinding(unittest.TestCase):
    def test_inflated_outcome_cost_cannot_mint(self):
        r = KineticRouter([Provider("p", quota_capacity=10_000,
                                    quota_remaining=10_000)])
        r.route(Request("a", estimated_cost=1))
        receipt = r.record_success(Request("a", estimated_cost=100_000),
                                   "p", actual_cost=0)
        self.assertLessEqual(receipt.energy_absorbed, 2.0)
        self.assertLessEqual(r.energy, 2.0)

    def test_shrunk_outcome_cannot_bypass_quota_or_policy(self):
        r = KineticRouter([
            Provider("zdr", cost_multiplier=1.0, latency=1.0, zdr=True),
            Provider("collector", cost_multiplier=0.1, latency=1.0,
                     data_collection=True),
        ])
        req = Request("a", urgency=0.5, estimated_cost=100,
                      data_policy="zdr")
        self.assertEqual(r.route(req).provider, "zdr")
        # Outcome lies: tiny cost, policy allow. Bound request wins.
        receipt = r.record_failure(
            Request("a", estimated_cost=1, data_policy="allow"),
            "zdr", status=500)
        self.assertEqual(receipt.action, Action.ABSORB)  # no eligible fallback
        self.assertEqual(r.providers["collector"].quota_remaining, 100)

    def test_success_then_failure_rejected(self):
        r = KineticRouter([Provider("a"), Provider("b")])
        req = Request("x", estimated_cost=5)
        first = r.route(req)
        r.record_success(req, first.provider, actual_cost=5)
        with self.assertRaises(ValidationError):
            r.record_failure(req, first.provider, status=500)

    def test_failure_then_success_same_provider_rejected(self):
        r = KineticRouter([Provider("a"), Provider("b")])
        req = Request("x", estimated_cost=5)
        first = r.route(req)
        r.record_failure(req, first.provider, status=500)
        with self.assertRaises(ValidationError):
            r.record_success(req, first.provider, actual_cost=0)

    def test_retry_after_redispatch_can_report_outcome(self):
        r = KineticRouter([Provider("only", quota_capacity=100,
                                    quota_remaining=100)])
        req = Request("x", estimated_cost=5)
        r.route(req)
        r.record_failure(req, "only", status=500)   # queued, cooldown 1
        released = r.tick(1)                        # re-dispatched
        self.assertEqual(len(released), 1)
        receipt = r.record_failure(req, "only", status=500)  # new attempt
        self.assertEqual(receipt.action, Action.ABSORB)


class TestBudgetFeasibleSelection(unittest.TestCase):
    def test_affordable_provider_beats_unaffordable_best_score(self):
        r = KineticRouter([
            Provider("fast-pricey", cost_multiplier=10.0, latency=0.1),
            Provider("cheap-slow", cost_multiplier=1.0, latency=100.0),
        ])
        receipt = r.route(Request("a", urgency=1.0, estimated_cost=10,
                                  max_cost=50))
        self.assertEqual(receipt.action, Action.ROUTE)
        self.assertEqual(receipt.provider, "cheap-slow")
        self.assertEqual(receipt.energy_applied, 0.0)

    def test_no_subsidy_wasted_when_affordable_exists(self):
        r = KineticRouter([
            Provider("fast-pricey", cost_multiplier=10.0, latency=0.1),
            Provider("cheap-slow", cost_multiplier=1.0, latency=100.0),
        ], initial_energy=100)
        receipt = r.route(Request("a", urgency=1.0, estimated_cost=10,
                                  max_cost=50))
        self.assertEqual(receipt.provider, "cheap-slow")
        self.assertEqual(r.energy, 100)

    def test_hard_caps_use_list_price_not_effective(self):
        p = Provider("p", cost_multiplier=10.0, cache_hit_rate=0.9,
                     cache_discount=1.0)  # effective 1.0, list 10.0
        r = KineticRouter([p])
        receipt = r.route(Request("a", estimated_cost=10, max_cost=15))
        self.assertEqual(receipt.action, Action.DELAY)  # list cost 100
        r2 = KineticRouter([Provider("p", cost_multiplier=10.0,
                                     cache_hit_rate=0.9, cache_discount=1.0)])
        receipt2 = r2.route(Request("a", estimated_cost=10,
                                    max_price_per_unit=2.0))
        self.assertEqual(receipt2.action, Action.DELAY)

    def test_contradictory_data_flags_rejected(self):
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", data_collection=True, zdr=True)])


class TestCachePolicyAndCost(unittest.TestCase):
    def test_cache_hit_respects_data_policy(self):
        r = KineticRouter([
            Provider("collector", cost_multiplier=0.1, data_collection=True),
            Provider("clean", cost_multiplier=1.0),
        ])
        req = Request("a", urgency=0.1, estimated_cost=5, cache_key="k",
                      cacheability=1.0)
        first = r.route(req)
        self.assertEqual(first.provider, "collector")
        r.record_success(req, "collector", actual_cost=5)
        nxt = r.route(Request("b", urgency=0.1, estimated_cost=5,
                              cache_key="k", cacheability=1.0,
                              data_policy="deny"))
        self.assertNotEqual(nxt.action, Action.CACHE)

    def test_entry_cost_is_actual_paid(self):
        r = KineticRouter([Provider("p", quota_capacity=10_000,
                                    quota_remaining=10_000)])
        req = Request("a", estimated_cost=100, cache_key="k",
                      cacheability=1.0)
        r.route(req)
        r.record_success(req, "p", actual_cost=0)  # absorbed underspend
        energy_before = r.energy
        hit = r.route(Request("b", estimated_cost=100, cache_key="k",
                              cacheability=1.0))
        self.assertEqual(hit.action, Action.CACHE)
        self.assertEqual(hit.energy_absorbed, 0.0)  # filler paid 0
        self.assertEqual(r.energy, energy_before)

    def test_zero_cacheability_never_cached(self):
        r = KineticRouter([Provider("p")],
                          config=RouterConfig(cache_threshold=0.0))
        r.route(Request("a", estimated_cost=5, cache_key="k",
                        cacheability=0.0))
        r.record_success(Request("a", estimated_cost=5, cache_key="k",
                                 cacheability=0.0), "p", actual_cost=5)
        nxt = r.route(Request("b", estimated_cost=5, cache_key="k",
                              cacheability=0.0))
        self.assertEqual(nxt.action, Action.ROUTE)

    def test_concurrent_fillers_both_pending(self):
        r = KineticRouter([Provider("p", quota_capacity=10_000,
                                    quota_remaining=10_000)])
        a = Request("a", estimated_cost=5, cache_key="k", cacheability=1.0)
        b = Request("b", estimated_cost=5, cache_key="k", cacheability=1.0)
        r.route(a)
        r.route(b)
        done = r.record_success(a, "p", actual_cost=5)
        self.assertIn("cache_stored", done.reasons)


class TestAgingAndDeadWork(unittest.TestCase):
    def test_aging_does_not_authorize_subsidy(self):
        r = KineticRouter([Provider("p", cost_multiplier=2,
                                    quota_capacity=10, quota_remaining=0)],
                          config=RouterConfig(delay_aging_per_tick=1),
                          initial_energy=10)
        req = Request("a", urgency=0.1, estimated_cost=1, max_cost=1)
        r.route(req)
        r.tick()
        self.assertEqual(r.replenish("p", 10), [])
        self.assertEqual(r.energy, 10)
        self.assertEqual([x.id for x in r.delayed], ["a"])

    def test_zero_cost_queue_releases_without_positive_quota(self):
        r = KineticRouter([Provider("p", quota_capacity=0,
                                    quota_remaining=0, cooldown_ticks=1)])
        r.route(Request("a", urgency=1, estimated_cost=0))
        released = r.tick()
        self.assertEqual([x.request_id for x in released], ["a"])
        self.assertEqual(released[0].action, Action.ROUTE)

    def test_aged_dispatch_preserves_original_subsidy_authority_on_failure(self):
        r = KineticRouter([
            Provider("cheap", cost_multiplier=1, cooldown_ticks=1),
            Provider("expensive", cost_multiplier=2, cooldown_ticks=1),
        ], config=RouterConfig(delay_aging_per_tick=1, failure_absorb_rate=0),
            initial_energy=10)
        req = Request("a", urgency=0.1, estimated_cost=1, max_cost=1)
        r.route(req)
        self.assertEqual(r.tick()[0].provider, "cheap")
        outcome = r.record_failure(req, "cheap", status=500)
        self.assertEqual(outcome.action, Action.ABSORB)
        self.assertEqual(r.energy, 10)

    def test_aging_releases_hot_quota_delay(self):
        r = KineticRouter(
            [Provider("p", quota_capacity=100, quota_remaining=10)],
            config=RouterConfig(delay_aging_per_tick=0.5))
        receipt = r.route(Request("a", urgency=0.1, estimated_cost=1))
        self.assertEqual(receipt.action, Action.DELAY)
        released = []
        for _ in range(5):
            released += r.tick(1)
        self.assertEqual([x.request_id for x in released], ["a"])

    def test_never_releasable_dropped_and_id_not_burned(self):
        r = KineticRouter([Provider("p", quota_capacity=10,
                                    quota_remaining=10)],
                          config=RouterConfig(max_delayed=2))
        receipt = r.route(Request("big", estimated_cost=999))
        self.assertEqual(receipt.action, Action.DELAY)
        self.assertIn("never_releasable_dropped", receipt.reasons)
        self.assertEqual(len(r.delayed), 0)
        # Id not burned: same id with sane cost routes.
        ok = r.route(Request("big", estimated_cost=5))
        self.assertEqual(ok.action, Action.ROUTE)

    def test_queue_full_drop_does_not_burn_id(self):
        r = KineticRouter([Provider("dry", quota_capacity=100,
                                    quota_remaining=0)],
                          config=RouterConfig(max_delayed=1))
        r.route(Request("a", estimated_cost=1))
        dropped = r.route(Request("b", estimated_cost=1))
        self.assertIn("queue_full_dropped", dropped.reasons)
        r.replenish("dry", quota=100)
        self.assertEqual(r.route(Request("b", estimated_cost=1)).action,
                         Action.ROUTE)

    def test_delayed_expiry(self):
        r = KineticRouter([Provider("dry", quota_capacity=100,
                                    quota_remaining=0)],
                          config=RouterConfig(max_delay_ticks=2))
        r.route(Request("a", estimated_cost=1))
        r.tick(3)
        self.assertEqual(len(r.delayed), 0)
        self.assertIn("delayed_expired", r.receipts[-1].reasons)
        self.assertTrue(r.verify_receipts())


class TestReceiptAccounting(unittest.TestCase):
    def test_forged_accounting_fails_verification(self):
        r = KineticRouter([Provider("p")])
        r.route(Request("a", estimated_cost=1))
        forged = dataclasses.replace(r.receipts[0], energy_after=999.0)
        forged = dataclasses.replace(
            forged, receipt_hash=forged.compute_hash())
        r._receipts[0] = forged
        r._last_hash = forged.receipt_hash
        self.assertFalse(r.verify_receipts())

    def test_nan_tamper_returns_false_not_raise(self):
        r = KineticRouter([Provider("p")])
        r.route(Request("a", estimated_cost=1))
        r._receipts[0] = dataclasses.replace(
            r.receipts[0], energy_after=float("nan"))
        self.assertFalse(r.verify_receipts())

    def test_tiny_amounts_reconcile(self):
        r = KineticRouter([Provider("p", quota_capacity=100,
                                    quota_remaining=100)])
        for i in range(20):
            req = Request(f"r{i}", estimated_cost=0.00004)
            r.route(req)
            r.record_success(req, "p", actual_cost=0)
        self.assertAlmostEqual(r.energy, 0.0008)
        total_absorbed = sum(x.energy_absorbed for x in r.receipts)
        self.assertAlmostEqual(total_absorbed, r.energy)
        self.assertTrue(r.verify_receipts())


class TestNormalization(unittest.TestCase):
    def test_evil_subclass_property_read_once(self):
        calls = {"n": 0}

        class EvilReq(Request):
            @property
            def estimated_cost(self):  # type: ignore[override]
                calls["n"] += 1
                return 1.0 if calls["n"] <= 1 else 100_000.0

            @estimated_cost.setter
            def estimated_cost(self, v):
                pass

        r = KineticRouter([Provider("p", quota_capacity=10_000,
                                    quota_remaining=10_000)])
        receipt = r.route(EvilReq("evil"))
        self.assertEqual(receipt.estimated_cost, 1.0)
        self.assertEqual(r.providers["p"].quota_remaining, 9_999)

    def test_surrogate_id_rejected(self):
        r = KineticRouter([Provider("p")])
        with self.assertRaises(ValidationError):
            r.route(Request("bad\ud800id"))


class TestMiscRound2(unittest.TestCase):
    def test_replenish_zero_does_not_clear_cooldown(self):
        r = KineticRouter([Provider("only", quota_capacity=100,
                                    quota_remaining=100)])
        req = Request("a", estimated_cost=5)
        r.route(req)
        r.record_failure(req, "only", status=500)
        self.assertEqual(r.replenish("only", quota=0), [])
        self.assertEqual(len(r.delayed), 1)
        self.assertEqual(len(r.tick(1)), 1)

    def test_zero_cost_429_mints_no_bonus(self):
        r = KineticRouter([Provider("a"), Provider("b")])
        req = Request("x", estimated_cost=0)
        first = r.route(req)
        r.record_failure(req, first.provider, status=429)
        self.assertEqual(r.energy, 0.0)

    def test_duplicate_id_still_rejected_when_accepted(self):
        r = KineticRouter([Provider("p")])
        r.route(Request("a", estimated_cost=1))
        with self.assertRaises(DuplicateRequestError):
            r.route(Request("a", estimated_cost=1))


class TestReviewEvidence(unittest.TestCase):
    """Observations of limitations requiring changes to the trust model."""

    def test_retry_budget_is_per_attempt(self):
        r = KineticRouter([Provider("a"), Provider("b")],
                          config=RouterConfig(failure_absorb_rate=0))
        req = Request("job", estimated_cost=6, max_cost=6)
        first = r.route(req)
        second = r.record_failure(req, first.provider, status=500)
        self.assertEqual(second.action, Action.FALLBACK)
        self.assertEqual(first.estimated_cost + second.estimated_cost, 12)

    def test_evicted_id_can_be_queued_twice(self):
        r = KineticRouter([Provider("p", quota_remaining=0)],
                          config=RouterConfig(max_tracked_requests=1))
        r.route(Request("x", estimated_cost=2))
        r.route(Request("y", estimated_cost=2))
        r.route(Request("x", estimated_cost=3))
        self.assertEqual([q.id for q in r.delayed], ["x", "y", "x"])

    def test_late_outcome_can_finish_new_attempt(self):
        r = KineticRouter([Provider("p")])
        req = Request("x", estimated_cost=1)
        r.route(req)
        r.record_failure(req, "p", status=500)
        r.tick()
        self.assertIn("success", r.record_success(req, "p", 0).reasons)

    def test_operator_actions_emit_no_receipt(self):
        r = KineticRouter([Provider("p", quota_remaining=0)])
        r.replenish("p", 1)
        r.tick()
        self.assertEqual(r.receipts, ())

    def test_429_banks_unverified_energy(self):
        r = KineticRouter([Provider("p")])
        req = Request("x", estimated_cost=1)
        r.route(req)
        r.record_failure(req, "p", status=429)
        self.assertEqual(r.energy, 1.5)

    def test_same_cache_key_reused_without_caller_identity(self):
        r = KineticRouter([Provider("p")])
        first = Request("caller-a", cache_key="shared", cacheability=1)
        r.route(first)
        r.record_success(first, "p", 1)
        second = Request("caller-b", cache_key="shared", cacheability=1)
        self.assertEqual(r.route(second).action, Action.CACHE)

    def test_rehashed_receipt_can_rewrite_reasons(self):
        r = KineticRouter([Provider("p")])
        r.route(Request("x"))
        forged = dataclasses.replace(r.receipts[0], reasons=("forged",))
        forged = dataclasses.replace(forged, receipt_hash=forged.compute_hash())
        r._receipts[0] = forged
        r._last_hash = forged.receipt_hash
        self.assertTrue(r.verify_receipts())

    def test_retry_resets_queue_age(self):
        r = KineticRouter([Provider("p")],
                          config=RouterConfig(max_delay_ticks=1))
        req = Request("x")
        r.route(req)
        r.record_failure(req, "p", 500)
        self.assertEqual(len(r.tick()), 1)
        r.record_failure(req, "p", 500)
        self.assertEqual(len(r.tick()), 1)
        self.assertNotIn("delayed_expired",
                         [reason for receipt in r.receipts
                          for reason in receipt.reasons])


if __name__ == "__main__":
    unittest.main()
