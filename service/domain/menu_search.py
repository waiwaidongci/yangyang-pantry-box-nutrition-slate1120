"""Build and explain a durable safe pantry box slate with live supply and policy versions."""
import json
from collections import Counter

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import pantry_lots as supply, meal_needs as profiles, box_receipts as feedback
from .validation import instant, integer, token


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS menu_search_decisions(
            decision_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL,
            request_revision INTEGER NOT NULL,
            audience TEXT NOT NULL,
            as_of INTEGER NOT NULL,
            valid_until INTEGER NOT NULL CHECK(valid_until > as_of),
            candidates TEXT NOT NULL,
            exclusions TEXT NOT NULL,
            digest TEXT NOT NULL,
            FOREIGN KEY(request_id, request_revision)
                REFERENCES meal_needs_revisions(request_id, revision)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS menu_search_decisions_request
        ON menu_search_decisions(request_id, audience, as_of)
    """)


from itertools import combinations


def safe_foods(spec, criteria):
    eligible = []
    reasons = Counter()
    avoid = set(criteria["allergy"])
    diet = set(criteria["diet"])
    for item in spec["foods"]:
        if avoid.intersection(item["allergens"]):
            reasons["allergen"] += 1
        elif not diet <= set(item["labels"]):
            reasons["diet"] += 1
        elif item["expires"] <= criteria["meal_by"]:
            reasons["short_shelf_life"] += 1
        elif item["energy"] > criteria["energy_ceiling"]:
            reasons["energy"] += 1
        else:
            eligible.append(item)
    return eligible, dict(reasons)


def rank_subsets(items, requirements, avoid_spoilage):
    """Compare feasible nutrition sets by food families and usable remaining life."""
    target_servings = requirements["minimum_servings"]
    target_protein = requirements["minimum_protein"]
    best = None
    for count in range(1, min(requirements["space_lots"], len(items)) + 1):
        for subset in combinations(items, count):
            servings = sum(item["servings"] for item in subset)
            if servings < target_servings:
                continue
            protein = sum(item["protein"] for item in subset)
            if protein < target_protein:
                continue
            energy = sum(item["energy"] for item in subset)
            if energy > requirements["energy_ceiling"]:
                continue
            families = len({item["family"] for item in subset})
            rescue = sum(3 if item["expires"] - avoid_spoilage < 86400 else 0 for item in subset)
            components = {"food_variety": families * 10, "waste_reduction": rescue,
                          "serving_fit": max(0, 24 - (servings - target_servings) * 2)}
            details = {"lots": [item["lot"] for item in subset], "servings": servings, "protein": protein,
                       "energy": energy, "families": families}
            key = (-sum(components.values()), energy, count, details["lots"])
            if best is None or key < best[0]:
                best = (key, components, details)
    return (best[1], best[2]) if best is not None else (None, None)


def measure(spec, criteria, now):
    pickup_at = criteria["pickup_at"]
    if not max(now, spec["pickup"][0]) <= pickup_at < spec["pickup"][1]:
        return "pickup_window"
    if criteria["meal_by"] < pickup_at:
        return "invalid_meal_time"
    items, exclusions = safe_foods(spec, criteria)
    if not items:
        return "no_safe_lots"
    components, details = rank_subsets(items, criteria, criteria["meal_by"])
    if details is None:
        return "nutrition_shortfall"
    details["lot_exclusions"] = exclusions
    return {"components": components, "details": details}


def food_screen(db, data):
    request = profiles.read(db, data)
    item = supply.get(db, token(data["item_id"], "item_id"))
    if item["market"] != request["market"] or item["status"] != "available":
        return {"eligible_lots": [], "exclusions": {"pickup_unavailable": 1}}
    eligible, exclusions = safe_foods(item["spec"], request["criteria"])
    return {"eligible_lots": [row["lot"] for row in eligible], "exclusions": exclusions}


def require_retained_details(previous, current, now):
    if any(previous.get(key) != current.get(key) for key in ('lots',)):
        raise ServiceError(409, "decision_details_changed", "The saved recommendation must be regenerated")



def available_units(db, item, now):
    used = db.execute("""
        SELECT coalesce(sum(units),0) FROM box_pickup_ledger
        WHERE item_id=? AND (
            state='committed' OR
            (state='held' AND expires_at>? AND item_revision=?)
        )
    """, (item["item_id"], now, item["revision"])).fetchone()[0]
    return max(0, item["capacity"] - used)


def evaluate(db, request, now):
    candidates = []
    exclusions = Counter()
    for item in supply.latest(db, request["market"]):
        if item["status"] != "available":
            exclusions[item["status"]] += 1
            continue
        remaining = available_units(db, item, now)
        if remaining < request["units"]:
            exclusions["capacity"] += 1
            continue
        assessment = measure(item["spec"], request["criteria"], now)
        if isinstance(assessment, str):
            exclusions[assessment] += 1
            continue
        components = assessment["components"]
        components["operating_history"] = feedback.adjustment(db, item, now)
        candidates.append({"item_id": item["item_id"], "item_revision": item["revision"],
                           "score": sum(components.values()), "remaining": remaining,
                           "components": components, "details": assessment["details"]})
    candidates.sort(key=lambda candidate: (-candidate["score"], candidate["item_id"]))
    return candidates, dict(exclusions)


def read(db, data):
    identity = token(data["decision_id"], "decision_id")
    audience = token(data["audience"], "audience")
    row = db.execute(
        "SELECT * FROM menu_search_decisions WHERE decision_id=? AND audience=?", (identity, audience)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_decision", f"No safe pantry box slate for that audience")
    decision = dict(row)
    decision["candidates"] = json.loads(decision["candidates"])
    decision["exclusions"] = json.loads(decision["exclusions"])
    return public_result(decision)


def public_result(decision):
    result = {key: value for key, value in decision.items() if key not in {"audience", "digest"}}
    result["item_ids"] = [candidate["item_id"] for candidate in result["candidates"]]
    return result


def issue(db, data):
    identity = token(data["decision_id"], "decision_id")
    audience = token(data["audience"], "audience")
    request_id = token(data["request_id"], "request_id")
    now = instant(data["as_of"], "as_of")
    limit = integer(data.get("limit", 5), "limit", 1, 25)
    expected = data.get("request_revision")
    if expected is not None:
        expected = integer(expected, "request_revision", 1, 1000000)
    criteria_key = payload_hash([audience, request_id, now, limit, expected])
    stored = db.execute("SELECT audience,digest FROM menu_search_decisions WHERE decision_id=?",
                        (identity,)).fetchone()
    if stored:
        if tuple(stored) != (audience, criteria_key):
            raise ServiceError(409, "decision_conflict", "Decision identifiers cannot be reused")
        return read(db, data)
    request = profiles.authorize(profiles.get(db, request_id), audience)
    profiles.require_live(request, now)
    if expected is not None and expected != request["revision"]:
        raise ServiceError(409, "stale_request", "Refresh the meal requirements first")
    candidates, exclusions = evaluate(db, request, now)
    expiry = min(now + 480, request["valid_until"])
    candidates = candidates[:limit]
    db.execute("INSERT INTO menu_search_decisions VALUES(?,?,?,?,?,?,?,?,?)",
               (identity, request_id, request["revision"], audience, now, expiry,
                encode(candidates), encode(exclusions), criteria_key))
    return read(db, data)


def diagnose(db, data):
    request = profiles.read(db, data)
    now = instant(data["as_of"], "as_of")
    profiles.require_live(request, now)
    candidates, exclusions = evaluate(db, request, now)
    return {"request_revision": request["revision"], "eligible": len(candidates),
            "leading_score": candidates[0]["score"] if candidates else None,
            "exclusions": exclusions}


def decision_drift(db, data):
    old = read(db, data)
    request = profiles.authorize(profiles.get(db, old["request_id"]), data["audience"])
    now = instant(data["as_of"], "as_of")
    if now < old["as_of"]:
        raise ValueError("Drift checks cannot precede the original decision")
    profiles.require_live(request, now)
    candidates, _ = evaluate(db, request, now)
    versions = {x["item_id"]: x["item_revision"] for x in candidates}
    stale = [item["item_id"] for item in old["candidates"]
             if versions.get(item["item_id"]) != item["item_revision"]]
    return {"decision_id": old["decision_id"], "request_changed": old["request_revision"] != request["revision"],
            "stale_items": stale, "expired": now >= old["valid_until"]}
