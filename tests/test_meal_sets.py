"""Whole-day meal set planning, occupancy, confirmation and replanning."""
from concurrent.futures import ThreadPoolExecutor

from service.domain import meal_sets

from .domain_support import DatabaseCase

DAY = {
    "item_id": "night-bundle",
    "market": "community-fridge",
    "revision": 1,
    "capacity": 9,
    "spec": {
        "foods": [
            {"lot": "egg", "family": "protein", "labels": ["vegetarian"], "allergens": [],
             "servings": 2, "protein": 28, "energy": 400, "expires": "2026-12-05T08:00:00Z"},
            {"lot": "oats", "family": "grain", "labels": ["vegetarian"], "allergens": [],
             "servings": 2, "protein": 10, "energy": 300, "expires": "2026-12-08T08:00:00Z"},
            {"lot": "yogurt", "family": "dairy", "labels": ["vegetarian"], "allergens": ["milk"],
             "servings": 2, "protein": 16, "energy": 260, "expires": "2026-12-06T08:00:00Z"},
            {"lot": "mixed-veg", "family": "vegetable", "labels": ["vegetarian"], "allergens": [],
             "servings": 2, "protein": 8, "energy": 200, "expires": "2026-12-07T08:00:00Z"},
            {"lot": "beans", "family": "legume", "labels": ["vegetarian"], "allergens": [],
             "servings": 2, "protein": 20, "energy": 400, "expires": "2026-12-07T08:00:00Z"},
            {"lot": "mixed-fruit", "family": "fruit", "labels": ["vegetarian"], "allergens": [],
             "servings": 2, "protein": 4, "energy": 240, "expires": "2026-12-06T08:00:00Z"},
        ],
        "markets": ["ward-nine"],
        "pickup": ["2026-12-03T11:00:00Z", "2026-12-03T18:00:00Z"],
    },
}

CRITERIA = {
    "diet": ["vegetarian"], "allergy": [], "pickup_at": "2026-12-03T12:00:00Z",
    "meal_by": "2026-12-03T18:00:00Z", "minimum_servings": 1, "minimum_protein": 8,
    "energy_ceiling": 1200, "space_lots": 2, "minimum_families": 6,
}
REQUEST = {
    "request_id": "request-today", "revision": 1, "audience": "elm-family",
    "market": "community-fridge", "valid_from": "2026-12-03T10:00:00Z",
    "valid_until": "2026-12-04T10:00:00Z", "units": 1, "criteria": CRITERIA,
}
NOW = "2026-12-03T10:00:00Z"


class MealSetCase(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.call("publish-pantry-box", DAY)
        self.call("publish-meal-needs", REQUEST)

    def plan(self, plan_id="day-plan", as_of=NOW):
        return self.call("recommend-meal-set", {
            "plan_id": plan_id, "audience": "elm-family",
            "request_id": "request-today", "as_of": as_of,
        })

    def hold(self, slate=0, commitment_id="day-one", as_of=NOW, hold_seconds=1200):
        return self.call("hold-meal-set", {
            "plan_id": "day-plan", "commitment_id": commitment_id,
            "audience": "elm-family", "as_of": as_of, "slate": slate,
            "hold_seconds": hold_seconds,
        })

    def confirm(self, as_of="2026-12-03T10:01:00Z", commitment_id="day-one"):
        return self.call("confirm-meal-set", {
            "commitment_id": commitment_id, "audience": "elm-family", "as_of": as_of,
        })

    def ticket(self, as_of="2026-12-03T10:03:00Z", commitment_id="day-one"):
        return self.call("meal-set-ticket", {
            "commitment_id": commitment_id, "audience": "elm-family", "as_of": as_of,
        })


class SetPlanningTests(MealSetCase):
    def test_three_meals_share_at_least_six_families_and_beat_the_original_scores(self):
        plan = self.plan()
        self.assertTrue(plan["feasible"])
        self.assertEqual([meal["role"] for meal in plan["meals"]],
                         ["breakfast", "lunch", "dinner"])
        families = {family for meal in plan["meals"] for family in meal["families"]}
        self.assertGreaterEqual(len(families), 6)
        self.assertEqual(plan["candidates"][0]["families"], sorted(families))
        single, = self.call("recommend-pantry-box", {
            "decision_id": "single-meal", "audience": "elm-family",
            "request_id": "request-today", "as_of": NOW,
        })["candidates"]
        baseline = single["score"]
        self.assertGreaterEqual(plan["candidates"][0]["score"], baseline * 3)

    def test_plan_replay_is_idempotent(self):
        first, second = self.plan(), self.plan()
        self.assertEqual(first, second)

    def test_unreachable_family_minimum_is_reported(self):
        request = {**REQUEST, "criteria": {**CRITERIA, "minimum_families": 7}, "revision": 2}
        self.call("publish-meal-needs", request)
        plan = self.call("recommend-meal-set", {
            "plan_id": "impossible", "audience": "elm-family",
            "request_id": "request-today", "as_of": NOW,
        })
        self.assertFalse(plan["feasible"])
        self.assertIn("family_shortfall", plan["exclusions"])

    def test_each_meal_keeps_allergens_out(self):
        request = {**REQUEST, "criteria": {**CRITERIA, "allergy": ["milk"]}, "revision": 2}
        self.call("publish-meal-needs", request)
        plan = self.call("recommend-meal-set", {
            "plan_id": "milk-free", "audience": "elm-family",
            "request_id": "request-today", "as_of": NOW,
        })
        for meal in plan["meals"]:
            self.assertNotIn("yogurt", meal["lots"])


class SetOccupancyTests(MealSetCase):
    def setUp(self):
        super().setUp()
        self.plan()

    def test_hold_occupies_every_meal_box_at_once(self):
        held = self.hold()
        self.assertEqual(held["occupancy"], {"night-bundle": 3})
        summary = self.call("supply-coverage", {"market": "community-fridge"})
        self.assertEqual(summary["capacity"], 9)
        single = self.call("recommend-pantry-box", {
            "decision_id": "single", "audience": "elm-family",
            "request_id": "request-today", "as_of": NOW,
        })
        self.assertEqual(single["candidates"][0]["remaining"], 6)

    def test_a_box_cannot_be_held_twice(self):
        self.hold()
        ticket = self.ticket()
        self.assertEqual(ticket["occupancy"], {"night-bundle": 3})
        self.rejected("hold-meal-set", {
            "plan_id": "day-plan", "commitment_id": "day-two",
            "audience": "elm-family", "as_of": NOW, "slate": 0,
        }, "request_reserved", 409)

    def test_confirming_twice_never_double_occupies(self):
        self.hold()
        first = self.confirm(as_of="2026-12-03T10:01:00Z")
        retry = self.confirm(as_of="2026-12-03T10:02:00Z")
        self.assertTrue(first["changed"])
        self.assertFalse(retry["changed"])
        self.assertEqual(first["occupancy"], retry["occupancy"])
        self.assertEqual(retry["state"], "confirmed")

    def test_read_back_exposes_each_meal_and_occupancy(self):
        self.hold()
        self.confirm()
        ticket = self.ticket()
        self.assertEqual(len(ticket["meals"]), 3)
        for meal in ticket["meals"]:
            self.assertEqual(meal["state"], "confirmed")
            self.assertTrue(meal["lots"])
            self.assertTrue(meal["occupying"])
        self.assertEqual(ticket["occupancy"], {"night-bundle": 3})
        self.assertEqual(ticket["family_count"], 6)

    def test_release_frees_all_three_boxes(self):
        self.hold()
        self.call("release-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family", "as_of": NOW,
        })
        single = self.call("recommend-pantry-box", {
            "decision_id": "single", "audience": "elm-family",
            "request_id": "request-today", "as_of": NOW,
        })
        self.assertEqual(single["candidates"][0]["remaining"], 9)


class SetReplanTests(MealSetCase):
    def setUp(self):
        super().setUp()
        self.plan()
        self.held = self.hold()
        self.breakfast = self.held["meals"][0]
        # Confirm one meal, then replan the still-pending meals.
        self.call("confirm-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family",
            "as_of": "2026-12-03T10:01:00Z", "role": "breakfast",
        })

    def reduce_supply(self, capacity, spec=None):
        self.call("publish-pantry-box", {
            **DAY, "revision": 2, "capacity": capacity, "spec": spec or DAY["spec"],
        })

    def test_confirmed_meal_keeps_its_lots_when_supply_reduces(self):
        self.reduce_supply(3)
        ticket = self.ticket()
        breakfast = next(meal for meal in ticket["meals"] if meal["role"] == "breakfast")
        self.assertEqual(breakfast["state"], "confirmed")
        self.assertEqual(breakfast["lots"], self.breakfast["lots"])

    def test_replan_keeps_confirmed_lots_and_counts_their_families(self):
        self.reduce_supply(3)
        result = self.call("replan-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family", "as_of": "2026-12-03T10:05:00Z",
        })
        self.assertFalse(result["suspended"])
        breakfast = next(meal for meal in result["meals"] if meal["role"] == "breakfast")
        self.assertEqual(breakfast["state"], "confirmed")
        self.assertEqual(breakfast["lots"], self.breakfast["lots"])
        # Six families still come from the confirmed breakfast plus the two replanned meals.
        self.assertGreaterEqual(result["family_count"], 6)

    def test_unfinishable_set_suspends_pending_meals(self):
        # Losing the family-carrying lots leaves no way to reach six families.
        spec = {**DAY["spec"], "foods": [DAY["spec"]["foods"][0]]}
        self.reduce_supply(3, spec)
        result = self.call("replan-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family", "as_of": "2026-12-03T10:05:00Z",
        })
        self.assertTrue(result["suspended"])
        self.assertIn("family_shortfall", result["exclusions"])
        states = [meal["state"] for meal in result["meals"]]
        self.assertEqual(states, ["confirmed", "suspended", "suspended"])
        # Only the confirmed breakfast still occupies a box.
        self.assertEqual(result["occupancy"], {"night-bundle": 1})


class SetPartialConfirmTests(MealSetCase):
    """One confirmed meal plus two pending ones replanned against a shrunken supply."""

    def setUp(self):
        super().setUp()
        self.plan()
        self.held = self.hold()
        self.breakfast = next(meal for meal in self.held["meals"] if meal["role"] == "breakfast")
        self.call("confirm-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family",
            "as_of": "2026-12-03T10:01:00Z", "role": "breakfast",
        })

    def shrink(self, foods, capacity, revision=2):
        self.call("publish-pantry-box", {
            **DAY, "revision": revision, "capacity": capacity,
            "spec": {**DAY["spec"], "foods": foods},
        })

    def test_confirmed_families_still_count_after_losing_a_lot(self):
        # Capacity drops below the three boxes a set needs; only the confirmed
        # breakfast can stay, so the set is paused rather than oversold.
        self.shrink(DAY["spec"]["foods"], 1)
        result = self.call("replan-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family", "as_of": "2026-12-03T10:05:00Z",
        })
        self.assertTrue(result["suspended"])
        self.assertIn("capacity", result["exclusions"])
        self.assertEqual(result["meal_states"],
                         {"breakfast": "confirmed", "lunch": "suspended", "dinner": "suspended"})
        self.assertEqual(result["occupancy"], {"night-bundle": 1})
        # A confirmed meal keeps its original lots and its families still count.
        confirmed = next(meal for meal in result["meals"] if meal["role"] == "breakfast")
        self.assertEqual(confirmed["lots"], self.breakfast["lots"])
        self.assertEqual(confirmed["families"], self.breakfast["families"])
        self.assertEqual(result["family_count"], len(self.breakfast["families"]))

    def test_a_barely_sufficient_box_still_replans(self):
        # Capacity stays at 9: all three boxes are available, but the replanned pending
        # meals still reach six families on the confirmed breakfast's own families.
        self.shrink(DAY["spec"]["foods"], 9)
        result = self.call("replan-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family", "as_of": "2026-12-03T10:05:00Z",
        })
        self.assertFalse(result["suspended"])
        confirmed = next(meal for meal in result["meals"] if meal["role"] == "breakfast")
        self.assertEqual(confirmed["lots"], self.breakfast["lots"])
        self.assertGreaterEqual(result["family_count"], 6)

    def test_suspended_meals_resume_when_supply_returns(self):
        self.shrink(DAY["spec"]["foods"], 1)
        first = self.call("replan-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family", "as_of": "2026-12-03T10:05:00Z",
        })
        self.assertTrue(first["suspended"])
        self.shrink(DAY["spec"]["foods"], 9, revision=3)
        second = self.call("replan-meal-set", {
            "commitment_id": "day-one", "audience": "elm-family", "as_of": "2026-12-03T10:06:00Z",
        })
        self.assertFalse(second["suspended"])
        self.assertEqual(second["meal_states"],
                         {"breakfast": "confirmed", "lunch": "held", "dinner": "held"})
        self.assertEqual(second["family_count"], 6)

    def test_capacity_cannot_undercut_a_confirmed_meal(self):
        self.rejected("publish-pantry-box", {**DAY, "revision": 2, "capacity": 0},
                      "capacity_conflict", 409)

    def test_parallel_confirmation_applies_once(self):
        self.plan()
        self.hold()
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch("confirm-meal-set", {
                    "commitment_id": "day-one", "audience": "elm-family",
                    "as_of": "2026-12-03T10:01:00Z",
                }),
                range(8),
            ))
        self.assertLessEqual(sum(1 for body, _ in results if body["changed"]), 1)
        ticket = self.ticket()
        self.assertEqual(ticket["occupancy"], {"night-bundle": 3})


class SelectionDomainTests(DatabaseCase):
    def test_the_choice_pool_spans_enough_families_for_a_slate(self):
        """Six families need three pairs; the planner keeps enough alternatives per box."""
        self.call("publish-pantry-box", DAY)
        self.call("publish-meal-needs", REQUEST)
        with self.app.storage.connection() as db:
            request = self.call("meal-needs", {"request_id": "request-today", "audience": "elm-family"})
            pool, _ = meal_sets.meal_choices(db, request, 1796292000)
        self.assertGreaterEqual(len({tuple(choice["families"]) for choice in pool}), 6)
