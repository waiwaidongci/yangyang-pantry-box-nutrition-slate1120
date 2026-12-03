import unittest

from service.domain import meal_needs, menu_search, pantry_lots

from .domain_support import STEPS


class BoxRules(unittest.TestCase):
    def setUp(self):
        self.spec = pantry_lots.validate_spec(STEPS[0]["data"]["spec"])
        self.criteria = meal_needs.validate_criteria(STEPS[2]["data"]["criteria"])

    def test_declared_allergen_rejects_lot_even_with_better_macros(self):
        eligible, exclusions = menu_search.safe_foods(self.spec, self.criteria)
        self.assertEqual(exclusions, {"allergen": 1})
        self.assertNotIn("sesame-noodles", [lot["lot"] for lot in eligible])

    def test_shelf_label_at_end_time_rejects(self):
        self.criteria["meal_by"] = self.spec["foods"][0]["expires"]
        eligible, exclusions = menu_search.safe_foods(self.spec, self.criteria)
        self.assertEqual(exclusions, {"allergen": 1, "short_shelf_life": 1})
        self.assertEqual([lot["lot"] for lot in eligible], ["roasted-squash"])

    def test_energy_ceiling_applies_to_the_entire_box(self):
        self.criteria["energy_ceiling"] = 639
        self.assertEqual(menu_search.measure(self.spec, self.criteria, self.criteria["pickup_at"]),
                         "nutrition_shortfall")

    def test_pickups_after_meal_time_are_rejected(self):
        self.criteria["meal_by"] = self.criteria["pickup_at"] - 1
        self.assertEqual(menu_search.measure(self.spec, self.criteria, self.criteria["pickup_at"]),
                         "invalid_meal_time")

    def test_a_near_expiry_eligible_item_improves_rescue_score(self):
        option = menu_search.measure(self.spec, self.criteria, self.criteria["pickup_at"])
        self.assertEqual(option["components"]["waste_reduction"], 3)
        self.assertEqual(option["details"]["families"], 2)
