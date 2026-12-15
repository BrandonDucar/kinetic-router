"""Tests for the Kinetic Router prototype. Run: python3 -m unittest -v"""

import json
import unittest

from kinetic_router import Action, KineticRouter, Provider, Request, RouterConfig


def make_router(**kw) -> KineticRouter:
    providers = kw.pop("providers", None) or [
        Provider("cheap-slow", cost_multiplier=0.5, latency=4.0, reliability=0.9),
        Provider("fast-pricey", cost_multiplier=2.0, latency=0.5, reliability=0.99),
    ]
    return KineticRouter(providers, **kw)


class TestRouting(unittest.TestCase):
    def test_low_urgency_prefers_cheap(self):
        r = make_router()
        receipt = r.route(Request("a", urgency=0.1, estimated_cost=10))
        self.assertEqual(receipt.action, Action.ROUTE)
        self.assertEqual(receipt.provider, "cheap-slow")

    def test_urgent_prefers_fast(self):
        r = make_router()
        receipt = r.route(Request("a", urgency=1.0, estimated_cost=1))
        self.assertEqual(receipt.provider, "fast-pricey")
        self.assertIn("urgent_latency_weighted", receipt.reasons)

    def test_failure_risk_prefers_reliable(self):
        r = KineticRouter([
            Provider("flaky-cheap", cost_multiplier=0.9, latency=1.0, reliability=0.5),
            Provider("solid", cost_multiplier=1.0, latency=1.0, reliability=0.99),
        ])
        receipt = r.route(Request("a", urgency=0.5, estimated_cost=1, failure_risk=1.0))
        self.assertEqual(receipt.provider, "solid")

    def test_quota_decrements_and_hot_provider_is_protected(self):
        r = KineticRouter([
            Provider("hot", cost_multiplier=0.1, latency=1.0,
                     quota_capacity=100, quota_remaining=5),   # 5% left
            Provider("fresh", cost_multiplier=1.0, latency=1.0,
                     quota_capacity=100, quota_remaining=100),
        ])
        receipt = r.route(Request("a", urgency=0.5, estimated_cost=10))
        self.assertEqual(receipt.provider, "fresh")
        self.assertEqual(r.providers["fresh"].quota_remaining, 90)


class TestCacheAbsorption(unittest.TestCase):
    def test_cache_hit_absorbs_saving_as_energy(self):
        r = make_router()
        first = r.route(Request("a", urgency=0.5, estimated_cost=10,
                                cache_key="k1", cacheability=0.9))
        self.assertIn("cache_pending", first.reasons)
        r.record_success(Request("a", estimated_cost=10, cache_key="k1",
                                 cacheability=0.9), first.provider, actual_cost=10)
        second = r.route(Request("b", urgency=0.5, estimated_cost=10,
                                 cache_key="k1", cacheability=0.9))
        self.assertEqual(second.action, Action.CACHE)
        self.assertEqual(second.estimated_cost, 0.0)
        self.assertEqual(r.energy, 10.0)  # the saving was banked, not lost

    def test_uncacheable_request_never_served_from_cache(self):
        r = make_router()
        first = r.route(Request("a", estimated_cost=10, cache_key="k1", cacheability=0.9))
        r.record_success(Request("a", estimated_cost=10, cache_key="k1",
                                 cacheability=0.9), first.provider, actual_cost=10)
        receipt = r.route(Request("b", estimated_cost=10,
                                  cache_key="k1", cacheability=0.1))
        self.assertEqual(receipt.action, Action.ROUTE)


class TestFailureAbsorption(unittest.TestCase):
    def test_429_absorbs_cools_down_and_falls_back(self):
        r = make_router()
        req = Request("a", urgency=1.0, estimated_cost=1)
        self.assertEqual(r.route(req).provider, "fast-pricey")
        req = Request("a", urgency=0.8, estimated_cost=10)
        receipt = r.record_failure(req, "fast-pricey", status=429)
        self.assertEqual(receipt.action, Action.FALLBACK)
        self.assertEqual(receipt.provider, "cheap-slow")
        self.assertIn("rate_limited_429", receipt.reasons)
        self.assertGreater(receipt.energy_absorbed, 0)
        self.assertGreater(r.energy, 0)
        self.assertEqual(r.providers["fast-pricey"].quota_remaining, 0)
        self.assertFalse(r.providers["fast-pricey"].available)
        r.tick(3)
        r.replenish("fast-pricey", quota=50)
        self.assertTrue(r.providers["fast-pricey"].available)

    def test_failure_with_no_fallback_absorbs_and_queues(self):
        r = KineticRouter([Provider("only", quota_remaining=10)])
        req = Request("a", urgency=0.9, estimated_cost=4)
        r.route(req)
        receipt = r.record_failure(req, "only", status=500)
        self.assertEqual(receipt.action, Action.ABSORB)
        self.assertEqual([q.id for q in r.delayed], ["a"])
        self.assertGreater(r.energy, 0)

    def test_success_underspend_absorbed(self):
        r = make_router()
        req = Request("a", estimated_cost=10)
        r.route(req)
        receipt = r.record_success(req, "cheap-slow", actual_cost=6)
        self.assertEqual(receipt.energy_absorbed, 4.0)
        self.assertEqual(r.energy, 4.0)


class TestDelayAndRedistribution(unittest.TestCase):
    def test_no_capacity_delays_without_minting_energy(self):
        r = KineticRouter([Provider("dry", quota_remaining=0)])
        receipt = r.route(Request("a", urgency=0.2, estimated_cost=8))
        self.assertEqual(receipt.action, Action.DELAY)
        self.assertEqual([q.id for q in r.delayed], ["a"])
        self.assertEqual(r.energy, 0.0)  # no energy from unperformed work

    def test_replenish_releases_delayed_most_urgent_first(self):
        r = KineticRouter([Provider("pool", quota_capacity=100, quota_remaining=0)])
        r.route(Request("low", urgency=0.1, estimated_cost=5))
        r.route(Request("high", urgency=0.9, estimated_cost=5))
        released = r.replenish("pool", quota=100)
        self.assertEqual([x.request_id for x in released], ["high", "low"])
        self.assertTrue(all(x.action == Action.ROUTE for x in released))
        self.assertTrue(all("released_from_delay" in x.reasons for x in released))
        self.assertEqual(r.delayed, [])

    def test_low_urgency_delays_when_all_quota_hot(self):
        r = KineticRouter([
            Provider("a", quota_capacity=100, quota_remaining=10),
            Provider("b", quota_capacity=100, quota_remaining=5),
        ])
        receipt = r.route(Request("x", urgency=0.1, estimated_cost=1))
        self.assertEqual(receipt.action, Action.DELAY)
        self.assertIn("all_providers_quota_hot", receipt.reasons)


class TestBudgetAndSubsidy(unittest.TestCase):
    def test_stored_energy_subsidizes_urgent_over_budget(self):
        r = KineticRouter(
            [Provider("only", cost_multiplier=2.0, latency=0.5)],
            initial_energy=50,
        )
        receipt = r.route(Request("a", urgency=0.9, estimated_cost=10, max_cost=15))
        self.assertEqual(receipt.action, Action.ROUTE)
        self.assertEqual(receipt.energy_applied, 5.0)  # 20 cost - 15 cap
        self.assertEqual(r.energy, 45.0)
        self.assertIn("stored_energy_subsidy", receipt.reasons)

    def test_low_urgency_over_budget_delays_instead_of_overpaying(self):
        r = KineticRouter([Provider("only", cost_multiplier=2.0)])
        receipt = r.route(Request("a", urgency=0.1, estimated_cost=10, max_cost=5))
        self.assertEqual(receipt.action, Action.DELAY)
        self.assertIn("over_budget", receipt.reasons)

    def test_urgent_over_budget_without_energy_delays_hard_cap(self):
        r = KineticRouter([Provider("only", cost_multiplier=2.0)])
        receipt = r.route(Request("a", urgency=0.9, estimated_cost=10, max_cost=5))
        self.assertEqual(receipt.action, Action.DELAY)  # max_cost is hard
        self.assertIn("over_budget", receipt.reasons)


class TestReceiptsAndValidation(unittest.TestCase):
    def test_every_decision_emits_a_receipt(self):
        r = make_router()
        first = r.route(Request("a", estimated_cost=10, cache_key="k", cacheability=0.9))
        r.record_success(Request("a", estimated_cost=10, cache_key="k",
                                 cacheability=0.9), first.provider, actual_cost=10)
        r.route(Request("b", estimated_cost=10, cache_key="k", cacheability=0.9))
        r.route(Request("c", urgency=0.1, estimated_cost=5))
        r.record_failure(Request("c", estimated_cost=5), "cheap-slow", status=429)
        self.assertEqual(len(r.receipts), 5)
        self.assertEqual([x.seq for x in r.receipts], [1, 2, 3, 4, 5])
        self.assertTrue(r.verify_receipts())
        lines = r.receipts_jsonl().splitlines()
        self.assertEqual(len(lines), 5)
        for line in lines:
            d = json.loads(line)
            self.assertIn("action", d)
            self.assertIn("reasons", d)
            self.assertIn("energy_after", d)

    def test_energy_is_capped(self):
        r = KineticRouter([Provider("p")], config=RouterConfig(max_energy=5))
        r.route(Request("a", estimated_cost=100, cache_key="k", cacheability=1.0))
        r.record_success(Request("a", estimated_cost=100, cache_key="k",
                                 cacheability=1.0), "p", actual_cost=100)
        r.route(Request("b", estimated_cost=100, cache_key="k", cacheability=1.0))
        self.assertEqual(r.energy, 5.0)

    def test_invalid_inputs_raise(self):
        with self.assertRaises(ValueError):
            KineticRouter([])
        with self.assertRaises(ValueError):
            KineticRouter([Provider("x"), Provider("x")])
        r = make_router()
        with self.assertRaises(ValueError):
            r.route(Request("a", urgency=1.5))
        with self.assertRaises(ValueError):
            r.route(Request(""))
        with self.assertRaises(ValueError):
            r.record_failure(Request("a"), "nope", status=429)
        with self.assertRaises(ValueError):
            r.replenish("nope", 10)

    def test_status_snapshot(self):
        r = make_router()
        r.route(Request("a", estimated_cost=10))
        s = r.status()
        self.assertEqual(s["receipts"], 1)
        self.assertIn("cheap-slow", s["providers"])
        self.assertIn("energy", s)


if __name__ == "__main__":
    unittest.main()
