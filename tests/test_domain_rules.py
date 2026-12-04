import unittest

from service.domain import packing


class PackingRules(unittest.TestCase):
    def test_augmenting_residual_can_move_previous_assignment(self):
        result = packing.packs({"a": 1, "b": 1}, {"x": 1, "y": 1}, {"a": ["x", "y"], "b": ["x"]})
        self.assertEqual([(row["need"], row["tool"]) for row in result], [("a", "y"), ("b", "x")])

    def test_cannot_lend_same_tool_to_multiple_needs(self):
        result = packing.packs({"saw": 1, "sander": 1}, {"saw": 1}, {"sander": ["saw"]})
        self.assertIsNone(result)

    def test_chooses_exact_profiles_over_equally_available_tools(self):
        result = packing.packs({"saw": 2}, {"saw": 1, "cutter": 2}, {"saw": ["cutter"]})
        self.assertEqual([(r["tool"], r["units"], r["substituted"]) for r in result],
                         [("cutter", 1, True), ("saw", 1, False)])

    def test_checkout_cutoff_accounts_for_required_handoff(self):
        first = 1800000000
        spec = {"groups": ["trained"], "deposit": 100, "checkout_minutes": 10,
                "available": [first, first + 5000], "tools": {"saw": 1}, "substitutes": {}}
        criteria = {"group": "trained", "max_deposit": 100, "use_interval": [first + 600, first + 900],
                    "required": {"saw": 1}, "substitution_limit": 0}
        self.assertIsInstance(packing.measure(spec, criteria, first), dict)
        self.assertEqual(packing.measure(spec, criteria, first + 1), "checkout_window")
