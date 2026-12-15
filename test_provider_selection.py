"""Provider-selection mechanisms: effective price, percentile inputs,
exploration share, cache affinity, max price, data-policy eligibility,
tool-call quality. Run: python3 -m unittest -v"""

import unittest

from kinetic_router import (
    Action,
    KineticRouter,
    Provider,
    Request,
    RouterConfig,
    ValidationError,
)


class TestEffectivePrice(unittest.TestCase):
    def test_cache_economics_can_flip_routing(self):
        # List price says "b" is cheaper; measured cache economics say
        # "a" actually costs less per typical request.
        a = Provider("a", cost_multiplier=2.0, latency=1.0,
                     cache_hit_rate=0.9, cache_discount=0.9)
        b = Provider("b", cost_multiplier=1.0, latency=1.0)
        self.assertAlmostEqual(a.effective_multiplier, 0.38)
        r = KineticRouter([a, b])
        receipt = r.route(Request("x", urgency=0.1, estimated_cost=10))
        self.assertEqual(receipt.provider, "a")
        self.assertAlmostEqual(receipt.estimated_cost, 3.8)

    def test_effective_price_fields_validated(self):
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", cache_hit_rate=1.5)])
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", cache_discount=float("nan"))])


class TestPercentileInputs(unittest.TestCase):
    def test_urgent_work_scored_on_tail_latency(self):
        spiky = Provider("spiky", cost_multiplier=1.0, latency=1.0,
                         latency_p50=0.5, latency_p90=20.0)
        steady = Provider("steady", cost_multiplier=1.0, latency=2.0,
                          latency_p50=2.0, latency_p90=2.5)
        r = KineticRouter([spiky, steady])
        patient = r.route(Request("a", urgency=0.1, estimated_cost=1))
        self.assertEqual(patient.provider, "spiky")   # median wins
        urgent = r.route(Request("b", urgency=1.0, estimated_cost=1))
        self.assertEqual(urgent.provider, "steady")   # tail wins

    def test_soft_latency_throughput_preferences_deprioritize(self):
        slow = Provider("slow", cost_multiplier=0.5, latency=5.0,
                        latency_p90=9.0, throughput_p50=10.0)
        fast = Provider("fast", cost_multiplier=1.0, latency=1.0,
                        latency_p90=1.0, throughput_p50=100.0)
        r = KineticRouter([slow, fast])
        receipt = r.route(Request(
            "a", urgency=0.5, estimated_cost=1,
            preferred_max_latency=2.0, preferred_min_throughput=50.0))
        self.assertEqual(receipt.provider, "fast")
        # Soft, not hard: slow alone still serves.
        r2 = KineticRouter([Provider("slow", latency=5.0, latency_p90=9.0)])
        self.assertEqual(
            r2.route(Request("a", preferred_max_latency=1.0)).action,
            Action.ROUTE)

    def test_percentile_ordering_validated(self):
        with self.assertRaises(ValidationError):
            KineticRouter([Provider("p", latency_p50=5.0, latency_p90=1.0)])


class TestDataPolicyAndMaxPrice(unittest.TestCase):
    def test_data_policy_eligibility_is_hard(self):
        collector = Provider("collector", cost_multiplier=0.1,
                             data_collection=True)
        clean = Provider("clean", cost_multiplier=1.0)
        zdr = Provider("zdr", cost_multiplier=2.0, zdr=True)
        r = KineticRouter([collector, clean, zdr])
        self.assertEqual(
            r.route(Request("a", urgency=0.1, estimated_cost=10)).provider,
            "collector")
        self.assertEqual(
            r.route(Request("b", urgency=0.1, estimated_cost=10,
                            data_policy="deny")).provider,
            "clean")
        self.assertEqual(
            r.route(Request("c", urgency=0.1, estimated_cost=10,
                            data_policy="zdr")).provider,
            "zdr")
        with self.assertRaises(ValidationError):
            r.route(Request("d", data_policy="maybe"))

    def test_no_eligible_provider_queues_not_leaks(self):
        r = KineticRouter([Provider("collector", data_collection=True)])
        receipt = r.route(Request("a", data_policy="deny"))
        self.assertEqual(receipt.action, Action.DELAY)

    def test_max_price_per_unit_filters_on_effective_price(self):
        pricey = Provider("pricey", cost_multiplier=5.0, latency=0.5)
        cheap = Provider("cheap", cost_multiplier=1.0, latency=4.0)
        r = KineticRouter([pricey, cheap])
        receipt = r.route(Request("a", urgency=1.0, estimated_cost=1,
                                  max_price_per_unit=2.0))
        self.assertEqual(receipt.provider, "cheap")


class TestToolQualityAndAffinity(unittest.TestCase):
    def test_tool_quality_scores_when_tools_required(self):
        sloppy = Provider("sloppy", cost_multiplier=0.9, latency=1.0,
                          tool_call_quality=0.5)
        crisp = Provider("crisp", cost_multiplier=1.0, latency=1.0,
                         tool_call_quality=1.0)
        r = KineticRouter([sloppy, crisp])
        plain = r.route(Request("a", urgency=0.5, estimated_cost=1))
        self.assertEqual(plain.provider, "sloppy")
        tooled = r.route(Request("b", urgency=0.5, estimated_cost=1,
                                 requires_tools=True))
        self.assertEqual(tooled.provider, "crisp")

    def test_cache_affinity_sticks_to_warm_provider(self):
        a = Provider("a", cost_multiplier=1.0, latency=1.0)
        b = Provider("b", cost_multiplier=0.95, latency=1.0)
        r = KineticRouter([a, b], config=RouterConfig(affinity_bonus=5.0))
        first = r.route(Request("x1", urgency=1.0, estimated_cost=1,
                                affinity_key="conv-1"))
        # b is marginally better cold; force affinity to a via a second
        # router where a wins first, then b becomes cheaper on paper.
        r2 = KineticRouter(
            [Provider("a", cost_multiplier=0.9, latency=1.0),
             Provider("b", cost_multiplier=1.0, latency=1.0)],
            config=RouterConfig(affinity_bonus=5.0))
        self.assertEqual(
            r2.route(Request("y1", urgency=0.5, estimated_cost=10,
                             affinity_key="conv-9")).provider, "a")
        follow = r2.route(Request("y2", urgency=0.5, estimated_cost=10,
                                  affinity_key="conv-9"))
        self.assertEqual(follow.provider, "a")
        self.assertIn("cache_affinity", follow.reasons)
        self.assertEqual(first.action, Action.ROUTE)


class TestExploration(unittest.TestCase):
    def test_exploration_is_seeded_deterministic_and_flagged(self):
        def build():
            return KineticRouter(
                [Provider("best", cost_multiplier=1.0, latency=1.0,
                          quota_capacity=10_000, quota_remaining=10_000),
                 Provider("near", cost_multiplier=1.1, latency=1.0,
                          quota_capacity=10_000, quota_remaining=10_000)],
                config=RouterConfig(exploration_rate=1.0,
                                    exploration_seed=42,
                                    exploration_band=10.0))
        picks1 = [build().route(Request(f"r{i}", estimated_cost=1)).provider
                  for i in range(1)]
        r = build()
        receipts = [r.route(Request(f"r{i}", estimated_cost=1))
                    for i in range(10)]
        self.assertTrue(all(x.provider == "near" for x in receipts))
        self.assertTrue(all("exploration" in x.reasons for x in receipts))
        self.assertEqual(picks1, ["near"])  # same seed, same sequence
        self.assertTrue(r.verify_receipts())

    def test_exploration_respects_budget_and_band(self):
        r = KineticRouter(
            [Provider("best", cost_multiplier=1.0, latency=1.0),
             Provider("far", cost_multiplier=100.0, latency=1.0)],
            config=RouterConfig(exploration_rate=1.0, exploration_band=1.0))
        receipt = r.route(Request("a", estimated_cost=10, max_cost=20))
        self.assertEqual(receipt.provider, "best")  # far outside band

    def test_no_exploration_by_default(self):
        r = KineticRouter([Provider("best", cost_multiplier=1.0),
                           Provider("near", cost_multiplier=1.1)])
        for i in range(5):
            receipt = r.route(Request(f"r{i}", estimated_cost=1))
            self.assertEqual(receipt.provider, "best")
            self.assertNotIn("exploration", receipt.reasons)


class TestReleaseReceiptSpam(unittest.TestCase):
    def test_ticks_without_capacity_emit_no_receipts(self):
        r = KineticRouter([Provider("dry", quota_remaining=0)])
        r.route(Request("a", estimated_cost=1))
        before = len(r.receipts)
        for _ in range(5):
            self.assertEqual(r.tick(1), [])
        self.assertEqual(len(r.receipts), before)
        self.assertEqual(len(r.delayed), 1)
        self.assertTrue(r.verify_receipts())

    def test_replenish_that_cannot_help_emit_no_receipts(self):
        r = KineticRouter([Provider("p", cost_multiplier=10.0,
                                    quota_capacity=100, quota_remaining=0)])
        r.route(Request("a", urgency=0.9, estimated_cost=10, max_cost=5))
        before = len(r.receipts)
        self.assertEqual(r.replenish("p", quota=100), [])  # still over budget
        self.assertEqual(len(r.receipts), before)
        self.assertEqual(len(r.delayed), 1)

    def test_cache_disabled_never_claims_stored(self):
        r = KineticRouter([Provider("p")],
                          config=RouterConfig(cache_max_entries=0))
        first = r.route(Request("a", estimated_cost=1, cache_key="k",
                                cacheability=1.0))
        self.assertNotIn("cache_pending", first.reasons)
        done = r.record_success(Request("a", estimated_cost=1, cache_key="k",
                                        cacheability=1.0),
                                "p", actual_cost=1)
        self.assertNotIn("cache_stored", done.reasons)
        self.assertEqual(r.status()["cache_entries"], 0)


if __name__ == "__main__":
    unittest.main()
