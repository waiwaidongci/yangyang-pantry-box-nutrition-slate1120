"""One household receives a whole day of meals planned together.

Each meal repeats the original dietary criteria and picks a box plus its lots. Taken
together the three meals must span a minimum number of food families and reach at
least the sum of the meals' original scores. Publishing or holding a set occupies the
boxes for all three meals at once. After supply is reduced, confirmed meals keep their
original lots and pending meals are replanned from the remaining capacity, with the
families of confirmed meals still counting toward the set minimum. A set that cannot
be completed suspends its pending meals, which then stop occupying capacity.
Confirmation is idempotent, so a retried confirmation never reserves a box twice, and
reads expose every meal's lots and occupancy.
"""
from itertools import product
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import meal_needs as profiles, menu_search as ranking, pantry_lots as supply
from . import box_receipts as feedback, occupancy
from .validation import instant, integer, one_of, token

ROLES = ("breakfast", "lunch", "dinner")
DEFAULT_MINIMUM_FAMILIES = 6
DECISION_SECONDS = 480
MAX_OPTIONS_PER_BOX = 12
MAX_CHOICES = 40


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS meal_set_plans(
            plan_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL,
            request_revision INTEGER NOT NULL,
            audience TEXT NOT NULL,
            as_of INTEGER NOT NULL,
            valid_until INTEGER NOT NULL CHECK(valid_until > as_of),
            units INTEGER NOT NULL CHECK(units > 0),
            minimum_families INTEGER NOT NULL CHECK(minimum_families >= 1),
            minimum_score INTEGER NOT NULL CHECK(minimum_score >= 0),
            candidates TEXT NOT NULL,
            exclusions TEXT NOT NULL,
            digest TEXT NOT NULL,
            FOREIGN KEY(request_id, request_revision)
                REFERENCES meal_needs_revisions(request_id, revision)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS meal_set_plans_request
        ON meal_set_plans(request_id, audience, as_of)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS meal_set_reservations(
            commitment_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL REFERENCES meal_set_plans(plan_id),
            request_id TEXT NOT NULL,
            request_revision INTEGER NOT NULL,
            audience TEXT NOT NULL,
            units INTEGER NOT NULL CHECK(units > 0),
            state TEXT NOT NULL CHECK(state IN ('held','confirmed','released','expired')),
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL CHECK(expires_at > created_at),
            updated_at INTEGER NOT NULL CHECK(updated_at >= created_at),
            FOREIGN KEY(request_id, request_revision)
                REFERENCES meal_needs_revisions(request_id, revision)
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS meal_set_reservations_confirmed_request
        ON meal_set_reservations(request_id) WHERE state='confirmed'
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS meal_set_reservations_live
        ON meal_set_reservations(state, expires_at)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS meal_set_meals(
            commitment_id TEXT NOT NULL REFERENCES meal_set_reservations(commitment_id),
            role TEXT NOT NULL CHECK(role IN ('breakfast','lunch','dinner')),
            plan_sequence INTEGER NOT NULL CHECK(plan_sequence >= 1),
            item_id TEXT NOT NULL,
            item_revision INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            request_revision INTEGER NOT NULL,
            units INTEGER NOT NULL CHECK(units > 0),
            state TEXT NOT NULL CHECK(state IN ('held','confirmed','suspended','released','expired')),
            lot_selection TEXT NOT NULL,
            families TEXT NOT NULL,
            components TEXT NOT NULL,
            details TEXT NOT NULL,
            score INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL CHECK(updated_at >= created_at),
            expires_at INTEGER NOT NULL CHECK(expires_at > created_at),
            PRIMARY KEY(commitment_id, role, plan_sequence),
            FOREIGN KEY(item_id, item_revision) REFERENCES pantry_lots_revisions(item_id, revision),
            FOREIGN KEY(request_id, request_revision) REFERENCES meal_needs_revisions(request_id, revision)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS meal_set_meals_item
        ON meal_set_meals(item_id, item_revision, state)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS meal_set_meals_request
        ON meal_set_meals(request_id, state, expires_at)
    """)


# --- supply accounting --------------------------------------------------------

def available(db, item, now, exclude_held_commitment=None):
    """Boxes of an item still free, after single-box holds and whole-set occupancy."""
    used = ranking.reserved_units(db, item, now) + occupancy.meal_set_units(
        db, item["item_id"], item["revision"], now, exclude_held_commitment)
    return max(0, item["capacity"] - used)


def _choice_entry(db, item, option, now):
    components = dict(option["components"])
    components["operating_history"] = feedback.adjustment(db, item, now)
    return {"item_id": item["item_id"], "item_revision": item["revision"],
            "lots": list(option["details"]["lots"]),
            "families": list(option["families"]),
            "score": sum(components.values()), "components": components,
            "details": option["details"]}


def meal_choices(db, request, now, exclude_held_commitment=None):
    """Every (box, lot selection) that can serve one meal right now."""
    choices = []
    exclusions = {}
    for item in supply.latest(db, request["market"]):
        if item["status"] != "available":
            exclusions[item["status"]] = exclusions.get(item["status"], 0) + 1
            continue
        if available(db, item, now, exclude_held_commitment) < request["units"]:
            exclusions["capacity"] = exclusions.get("capacity", 0) + 1
            continue
        assessed = ranking.meal_options(item["spec"], request["criteria"], now)
        if isinstance(assessed, str):
            exclusions[assessed] = exclusions.get(assessed, 0) + 1
            continue
        entries = [_choice_entry(db, item, option, now) for option in assessed["options"]]
        # One best selection per distinct family set is what a slate needs; keep several
        # so the three meals can span the set's family minimum.
        kept = {}
        for entry in entries:
            kept.setdefault(tuple(entry["families"]), entry)
        choices.extend(list(kept.values())[:MAX_OPTIONS_PER_BOX])
    # Deterministic and bounded: best score first, then the widest family selections.
    choices.sort(key=lambda choice: (-choice["score"], tuple(choice["families"]),
                                     choice["item_id"], choice["lots"]))
    return choices[:MAX_CHOICES], exclusions


def baseline_score(choices):
    """The original per-meal score, which every meal in a set should retain."""
    return max((choice["score"] for choice in choices), default=0)


def _assignments(choices, roles, request, now_available):
    """Yield role assignments that do not overdraw any one box."""
    limits = {item_id: now_available[item_id] // request["units"]
              for item_id in {choice["item_id"] for choice in choices}}
    for assignment in product(choices, repeat=len(roles)):
        counts = {}
        for choice in assignment:
            counts[choice["item_id"]] = counts.get(choice["item_id"], 0) + 1
        if any(count > limits[item_id] for item_id, count in counts.items()):
            continue
        yield assignment


def _slate(assignment, roles):
    return [dict(choice, role=role) for role, choice in zip(roles, assignment)]


def _slate_key(slate):
    return (-sum(meal["score"] for meal in slate),
            sum(meal["details"]["energy"] for meal in slate),
            tuple(sorted(meal["item_id"] for meal in slate)),
            tuple((meal["role"], tuple(meal["lots"])) for meal in slate))


def plan_candidates(db, request, now, minimum_families, limit, exclude_held_commitment=None):
    """Choose feasible whole-day slates and explain why some boxes were skipped."""
    choices, exclusions = meal_choices(db, request, now, exclude_held_commitment)
    if not choices:
        return [], exclusions, 0
    # Every meal keeps the best original single-meal score, so the set must reach its sum.
    minimum_score = baseline_score(choices) * len(ROLES)
    available_units = {}
    for choice in choices:
        if choice["item_id"] not in available_units:
            item = supply.get(db, choice["item_id"], choice["item_revision"])
            available_units[choice["item_id"]] = available(
                db, item, now, exclude_held_commitment)
    candidates = []
    family_short = False
    score_short = False
    for assignment in _assignments(choices, ROLES, request, available_units):
        slate = _slate(assignment, ROLES)
        families = sorted({family for meal in slate for family in meal["families"]})
        if len(families) < minimum_families:
            family_short = True
            continue
        score = sum(meal["score"] for meal in slate)
        if score < minimum_score:
            score_short = True
            continue
        candidates.append({
            "meals": slate,
            "families": families,
            "family_count": len(families),
            "score": score,
            "energy": sum(meal["details"]["energy"] for meal in slate),
            "item_ids": sorted({meal["item_id"] for meal in slate}),
            "occupancy": {item_id: sum(1 for meal in slate if meal["item_id"] == item_id)
                          * request["units"] for item_id in {meal["item_id"] for meal in slate}},
            "roles": list(ROLES),
        })
    if family_short:
        exclusions["family_shortfall"] = 1
    if score_short:
        exclusions["score_shortfall"] = 1
    candidates.sort(key=lambda candidate: _slate_key(candidate["meals"]))
    return candidates[:limit], exclusions, minimum_score


def request_minimum_families(request):
    return request["criteria"].get("minimum_families", DEFAULT_MINIMUM_FAMILIES)


# --- plan storage -------------------------------------------------------------

def _load_plan(row):
    plan = dict(row)
    plan["candidates"] = json.loads(plan["candidates"])
    plan["exclusions"] = json.loads(plan["exclusions"])
    return plan


def _load(db, plan_id, audience):
    row = db.execute(
        "SELECT * FROM meal_set_plans WHERE plan_id=? AND audience=?", (plan_id, audience)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_meal_set_plan", "No whole-meal plan for that audience")
    return _load_plan(row)


def read_plan(db, data):
    return public_plan(_load(db, token(data["plan_id"], "plan_id"),
                             token(data["audience"], "audience")))


def public_plan(plan):
    result = {key: value for key, value in plan.items() if key not in {"audience", "digest"}}
    result["roles"] = list(ROLES)
    result["feasible"] = bool(plan["candidates"])
    result["item_ids"] = plan["candidates"][0]["item_ids"] if plan["candidates"] else []
    first = plan["candidates"][0]["meals"] if plan["candidates"] else []
    result["meals"] = [{"role": meal["role"], "item_id": meal["item_id"],
                        "lots": meal["lots"], "families": meal["families"]}
                       for meal in first]
    return result


def issue(db, data):
    identity = token(data["plan_id"], "plan_id")
    audience = token(data["audience"], "audience")
    request_id = token(data["request_id"], "request_id")
    now = instant(data["as_of"], "as_of")
    limit = integer(data.get("limit", 5), "limit", 1, 9)
    expected = data.get("request_revision")
    if expected is not None:
        expected = integer(expected, "request_revision", 1, 1000000)
    digest = payload_hash([audience, request_id, now, limit, expected])
    stored = db.execute("SELECT audience,digest FROM meal_set_plans WHERE plan_id=?",
                        (identity,)).fetchone()
    if stored:
        if tuple(stored) != (audience, digest):
            raise ServiceError(409, "plan_conflict", "Plan identifiers cannot be reused")
        return public_plan(_load(db, identity, audience))
    request = profiles.authorize(profiles.get(db, request_id), audience)
    profiles.require_live(request, now)
    if expected is not None and expected != request["revision"]:
        raise ServiceError(409, "stale_request", "Refresh the meal requirements first")
    minimum_families = request_minimum_families(request)
    candidates, exclusions, minimum_score = plan_candidates(
        db, request, now, minimum_families, limit)
    plan = dict(plan_id=identity, request_id=request_id, request_revision=request["revision"],
                audience=audience, as_of=now,
                valid_until=min(now + DECISION_SECONDS, request["valid_until"]),
                units=request["units"], minimum_families=minimum_families,
                minimum_score=minimum_score, candidates=candidates,
                exclusions=exclusions, digest=digest)
    db.execute("INSERT INTO meal_set_plans VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
               (identity, request_id, request["revision"], audience, now, plan["valid_until"],
                request["units"], minimum_families, minimum_score, encode(candidates),
                encode(exclusions), digest))
    return public_plan(plan)


# --- reservations -------------------------------------------------------------

def _reservation(db, commitment_id, audience):
    row = db.execute(
        "SELECT * FROM meal_set_reservations WHERE commitment_id=? AND audience=?",
        (commitment_id, audience),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_commitment", "No matching set commitment for the current audience")
    return dict(row)


def _active_meals(db, commitment_id):
    """Latest active row per role; released rows are superseded plans."""
    rows = db.execute(
        "SELECT * FROM meal_set_meals WHERE commitment_id=? AND state<>'released' "
        "ORDER BY role, plan_sequence DESC", (commitment_id,)
    ).fetchall()
    latest = {}
    for row in rows:
        latest.setdefault(row["role"], row)
    return {role: dict(latest[role]) for role in ROLES if role in latest}


def _meal_report(db, meal, record, now):
    item = supply.get(db, meal["item_id"], meal["item_revision"])
    current = supply.get(db, meal["item_id"])
    live = record["state"] == "held" and record["expires_at"] > now
    occupying = meal["state"] == "confirmed" or (meal["state"] == "held" and live)
    report = {key: meal[key] for key in
              ("role", "item_id", "item_revision", "units", "state", "score", "plan_sequence")}
    report["lots"] = json.loads(meal["lot_selection"])
    report["families"] = json.loads(meal["families"])
    report["components"] = json.loads(meal["components"])
    report["details"] = json.loads(meal["details"])
    report["occupying"] = occupying
    report["current_item_revision"] = current["revision"]
    report["current_item_status"] = current["status"]
    report["item_capacity"] = current["capacity"]
    report["available_now"] = ranking.available_units(db, current, now)
    if meal["state"] == "held":
        if record["state"] == "held" and record["expires_at"] <= now:
            report["effective_state"] = "expired"
        elif current["revision"] != meal["item_revision"] or current["status"] != "available":
            report["effective_state"] = "stale"
    return report


def ticket(db, commitment_id, audience, now):
    record = _reservation(db, commitment_id, audience)
    plan = db.execute("SELECT * FROM meal_set_plans WHERE plan_id=?",
                      (record["plan_id"],)).fetchone()
    if plan is None:
        raise ServiceError(404, "unknown_meal_set_plan", "The plan behind this commitment is missing")
    meals = _active_meals(db, commitment_id)
    report = []
    for role in ROLES:
        if role not in meals:
            continue
        entry = _meal_report(db, meals[role], record, now)
        entry["effective_state"] = entry.get("effective_state", entry["state"])
        report.append(entry)
    occupying = [meal for meal in report
                 if meal["state"] == "confirmed" or (meal["state"] == "held" and record["state"] == "held"
                                                     and record["expires_at"] > now)]
    effective = record["state"]
    if effective == "held" and record["expires_at"] <= now:
        effective = "expired"
    families = sorted({family for meal in occupying for family in meal["families"]})
    occupancy_units = {}
    for meal in occupying:
        occupancy_units[meal["item_id"]] = occupancy_units.get(meal["item_id"], 0) + meal["units"]
    return {
        **record,
        "effective_state": effective,
        "minimum_families": plan["minimum_families"],
        "minimum_score": plan["minimum_score"],
        "roles": list(ROLES),
        "meals": report,
        "meal_states": {meal["role"]: meal["effective_state"] for meal in report},
        "families": families,
        "family_count": len(families),
        "score": sum(meal["score"] for meal in occupying),
        "occupancy": occupancy_units,
        "occupying": bool(occupying),
    }


def read(db, data):
    commitment_id = token(data["commitment_id"], "commitment_id")
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    return ticket(db, commitment_id, audience, now)


def _insert_meals(db, record, slate, sequence, now, expires):
    for meal in slate:
        db.execute("""
            INSERT INTO meal_set_meals(commitment_id,role,plan_sequence,item_id,item_revision,
                request_id,request_revision,units,state,lot_selection,families,components,
                details,score,created_at,updated_at,expires_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (record["commitment_id"], meal["role"], sequence, meal["item_id"],
              meal["item_revision"], record["request_id"], record["request_revision"],
              record["units"], "held", encode(meal["lots"]), encode(meal["families"]),
              encode(meal["components"]), encode(meal["details"]), meal["score"],
              now, now, expires))


def _existing(db, identity):
    row = db.execute("SELECT * FROM meal_set_reservations WHERE commitment_id=?",
                     (identity,)).fetchone()
    return dict(row) if row else None


def hold(db, data):
    identity = token(data["commitment_id"], "commitment_id")
    audience = token(data["audience"], "audience")
    plan = read_plan(db, data)
    slate_index = integer(data.get("slate", 0), "slate", 0, len(plan["candidates"]))
    now = instant(data["as_of"], "as_of")
    seconds = integer(data.get("hold_seconds", 180), "hold_seconds", 30, 1200)
    if not plan["as_of"] <= now < plan["valid_until"]:
        raise ServiceError(409, "plan_expired", "The whole-meal plan is outside its active window")
    if slate_index >= len(plan["candidates"]):
        raise ServiceError(409, "unranked_slate", "Select a slate from the saved whole-meal plan")
    candidate = plan["candidates"][slate_index]
    expires = min(now + seconds, plan["valid_until"])
    previous = _existing(db, identity)
    if previous:
        if (previous["audience"], previous["plan_id"], previous["created_at"],
            previous["expires_at"], previous["state"]) == (
                audience, plan["plan_id"], now, expires, "held"):
            return ticket(db, identity, audience, now)
        raise ServiceError(409, "commitment_conflict", "Commitment identifiers cannot be reassigned")
    request = profiles.authorize(profiles.get(db, plan["request_id"]), audience)
    if request["revision"] != plan["request_revision"]:
        raise ServiceError(409, "stale_request", "The current request revision differs from the plan")
    profiles.require_live(request, now)
    if occupancy.request_has_meal(db, request["request_id"], request["revision"], now):
        raise ServiceError(409, "request_reserved", "The request already has an active commitment")
    # Recheck every lot and every box against the live supply before taking capacity.
    current = {}
    for meal in candidate["meals"]:
        item = supply.get(db, meal["item_id"])
        if item["revision"] != meal["item_revision"] or item["status"] != "available":
            raise ServiceError(409, "stale_supply", "Supply changed after the plan was made")
        ranking.require_retained_meal(meal["details"], item["spec"], request["criteria"], now)
        current[meal["item_id"]] = item
    for item_id, units in candidate["occupancy"].items():
        if available(db, current[item_id], now) < units:
            raise ServiceError(409, "exhausted_supply", "Refresh the whole-meal plan before reserving")
    db.execute("INSERT INTO meal_set_reservations VALUES(?,?,?,?,?,?,?,?,?,?)",
               (identity, plan["plan_id"], request["request_id"], request["revision"],
                audience, request["units"], "held", now, expires, now))
    record = dict(commitment_id=identity, request_id=request["request_id"],
                  request_revision=request["revision"], units=request["units"])
    _insert_meals(db, record, candidate["meals"], 1, now, expires)
    return ticket(db, identity, audience, now)


def _meal_gate(db, meal, record, now):
    """A live revision and enough capacity for a held meal being confirmed."""
    item = supply.get(db, meal["item_id"])
    if item["revision"] != meal["item_revision"] or item["status"] != "available":
        return "stale_supply"
    used = ranking.reserved_units(db, item, now) + occupancy.meal_set_units(
        db, item["item_id"], item["revision"], now,
        exclude_held_commitment=record["commitment_id"])
    # Set occupancy above already counts our confirmed meals; only the held meals now
    # being confirmed need adding.
    own = db.execute("""
        SELECT coalesce(sum(units),0) FROM meal_set_meals
        WHERE commitment_id=? AND item_id=? AND state='held'
    """, (record["commitment_id"], item["item_id"])).fetchone()[0]
    if item["capacity"] < used + own:
        return "exhausted_supply"
    return None


def confirm(db, data):
    """Confirm one meal, or all still-pending meals when no role is named.

    A retried confirmation of an already-confirmed meal changes nothing, so the boxes
    are never occupied twice.
    """
    commitment_id = token(data["commitment_id"], "commitment_id")
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    role = data.get("role")
    if role is not None:
        role = one_of(role, "role", ROLES)
    record = _reservation(db, commitment_id, audience)
    if now < record["updated_at"]:
        raise ValueError("State transitions cannot move backwards in time")
    if record["state"] == "released":
        raise ServiceError(409, "invalid_transition", "A released set cannot be confirmed")
    if record["state"] == "expired":
        raise ServiceError(409, "commitment_expired", "The hold has expired")
    meals = _active_meals(db, commitment_id)
    if role is not None and role not in meals:
        raise ServiceError(404, "unknown_meal", "No meal for that role on this commitment")
    targets = [meals[role]] if role is not None else [meals[name] for name in ROLES
                                                      if name in meals]
    pending = [meal for meal in targets if meal["state"] == "held"]
    if not pending:
        # Already confirmed (or suspended): report the current state without new boxes.
        confirmed = [meal for meal in targets if meal["state"] == "confirmed"]
        if not confirmed:
            raise ServiceError(409, "invalid_transition", "The meal cannot be confirmed while suspended")
        return {**ticket(db, commitment_id, audience, now), "changed": False}
    if record["expires_at"] <= now:
        raise ServiceError(409, "commitment_expired", "The hold has expired")
    request = profiles.authorize(profiles.get(db, record["request_id"]), audience)
    if request["revision"] != record["request_revision"]:
        raise ServiceError(409, "stale_request", "The current request revision differs from the plan")
    profiles.require_live(request, now)
    for meal in pending:
        failure = _meal_gate(db, meal, record, now)
        if failure:
            raise ServiceError(409, failure, "Refresh the whole-meal plan before confirming")
    db.execute("UPDATE meal_set_meals SET state='confirmed',updated_at=? "
               "WHERE commitment_id=? AND state='held' AND role IN ({})".format(
                   ",".join("?" for _ in pending)),
               (now, commitment_id, *(meal["role"] for meal in pending)))
    complete = all(meal["state"] == "confirmed"
                   for meal in _active_meals(db, commitment_id).values())
    state = "confirmed" if complete else record["state"]
    db.execute("UPDATE meal_set_reservations SET state=?,updated_at=? WHERE commitment_id=?",
               (state, now, commitment_id))
    return {**ticket(db, commitment_id, audience, now), "changed": True}


def release(db, data):
    commitment_id = token(data["commitment_id"], "commitment_id")
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    record = _reservation(db, commitment_id, audience)
    if now < record["updated_at"]:
        raise ValueError("State transitions cannot move backwards in time")
    if record["state"] == "released":
        return {**ticket(db, commitment_id, audience, now), "changed": False}
    if record["state"] == "confirmed":
        raise ServiceError(409, "invalid_transition", "Confirmed set meals cannot be released")
    if record["state"] not in {"held"}:
        raise ServiceError(409, "invalid_transition", f"Cannot release a {record['state']} commitment")
    db.execute("UPDATE meal_set_reservations SET state='released',updated_at=? WHERE commitment_id=?",
               (now, commitment_id))
    db.execute("UPDATE meal_set_meals SET state='released',updated_at=? "
               "WHERE commitment_id=? AND state IN ('held','suspended')", (now, commitment_id))
    return {**ticket(db, commitment_id, audience, now), "changed": True}


# --- replanning after a supply reduction -------------------------------------

def _pending_roles(meals):
    return [role for role in ROLES
            if role in meals and meals[role]["state"] in {"held", "suspended"}]


def _confirmed_meal(meal):
    return {"role": meal["role"], "item_id": meal["item_id"],
            "item_revision": meal["item_revision"], "units": meal["units"],
            "lots": json.loads(meal["lot_selection"]),
            "families": json.loads(meal["families"]),
            "score": meal["score"], "components": json.loads(meal["components"]),
            "details": json.loads(meal["details"])}


def _replan_slate(db, request, now, pending_roles, confirmed_meals, minimum_families,
                  minimum_score, commitment_id):
    fixed = [_confirmed_meal(meal) for meal in confirmed_meals]
    fixed_families = {family for meal in fixed for family in meal["families"]}
    fixed_score = sum(meal["score"] for meal in fixed)
    # Whole-set occupancy still charges this set's confirmed meals and frees the held
    # ones being replaced, so the live free count is what the pending meals may use.
    choices, exclusions = meal_choices(db, request, now, exclude_held_commitment=commitment_id)
    if not choices:
        return None, exclusions
    available_units = {}
    for choice in choices:
        if choice["item_id"] not in available_units:
            item = supply.get(db, choice["item_id"], choice["item_revision"])
            available_units[choice["item_id"]] = available(
                db, item, now, exclude_held_commitment=commitment_id)
    family_short = False
    score_short = False
    best = None
    for assignment in _assignments(choices, pending_roles, request, available_units):
        slate = _slate(assignment, pending_roles)
        families = sorted(fixed_families | {family for meal in slate for family in meal["families"]})
        if len(families) < minimum_families:
            family_short = True
            continue
        score = fixed_score + sum(meal["score"] for meal in slate)
        if score < minimum_score:
            score_short = True
            continue
        candidate = {"meals": slate, "families": families, "score": score,
                     "energy": sum(meal["details"]["energy"] for meal in slate)}
        if best is None or _slate_key(candidate["meals"]) < _slate_key(best["meals"]):
            best = candidate
    if best is None:
        # The families of confirmed meals still count; only report the real blocker.
        if family_short:
            exclusions["family_shortfall"] = 1
        if score_short:
            exclusions["score_shortfall"] = 1
    return best, exclusions


def replan(db, data):
    commitment_id = token(data["commitment_id"], "commitment_id")
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    record = _reservation(db, commitment_id, audience)
    if now < record["updated_at"]:
        raise ValueError("State transitions cannot move backwards in time")
    if record["state"] != "held":
        if record["state"] == "confirmed":
            raise ServiceError(409, "invalid_transition", "Confirmed set meals are not replanned")
        raise ServiceError(409, "invalid_transition", f"Cannot replan a {record['state']} commitment")
    if record["expires_at"] <= now:
        raise ServiceError(409, "commitment_expired", "The hold has expired")
    request = profiles.authorize(profiles.get(db, record["request_id"]), audience)
    if request["revision"] != record["request_revision"]:
        raise ServiceError(409, "stale_request", "The current request revision differs from the plan")
    profiles.require_live(request, now)
    plan = db.execute("SELECT * FROM meal_set_plans WHERE plan_id=?",
                      (record["plan_id"],)).fetchone()
    if plan is None:
        raise ServiceError(404, "unknown_meal_set_plan", "The plan behind this commitment is missing")
    meals = _active_meals(db, commitment_id)
    pending = _pending_roles(meals)
    if not pending:
        return {**ticket(db, commitment_id, audience, now), "changed": False, "suspended": False}
    confirmed = [meals[role] for role in ROLES
                 if role in meals and meals[role]["state"] == "confirmed"]
    slate, exclusions = _replan_slate(
        db, request, now, pending, confirmed, plan["minimum_families"],
        plan["minimum_score"], commitment_id)
    if slate is None:
        # The whole set cannot be completed: pause the pending meals and free their boxes.
        db.execute("UPDATE meal_set_meals SET state='suspended',updated_at=? "
                   "WHERE commitment_id=? AND state IN ('held','suspended')", (now, commitment_id))
        db.execute("UPDATE meal_set_reservations SET updated_at=? WHERE commitment_id=?",
                   (now, commitment_id))
        return {**ticket(db, commitment_id, audience, now), "changed": True,
                "suspended": True, "exclusions": exclusions}
    sequence = db.execute("SELECT max(plan_sequence) FROM meal_set_meals WHERE commitment_id=?",
                          (commitment_id,)).fetchone()[0] + 1
    db.execute("UPDATE meal_set_meals SET state='released',updated_at=? "
               "WHERE commitment_id=? AND state IN ('held','suspended') AND role IN ({})".format(
                   ",".join("?" for _ in pending)),
               (now, commitment_id, *pending))
    _insert_meals(db, record, slate["meals"], sequence, now, record["expires_at"])
    db.execute("UPDATE meal_set_reservations SET updated_at=? WHERE commitment_id=?",
               (now, commitment_id))
    return {**ticket(db, commitment_id, audience, now), "changed": True,
            "suspended": False, "exclusions": exclusions}


def expire(db, data):
    now = instant(data["as_of"], "as_of")
    audience = token(data["audience"], "audience")
    result = db.execute("UPDATE meal_set_reservations SET state='expired',updated_at=? "
                        "WHERE audience=? AND state='held' AND expires_at<=?",
                        (now, audience, now))
    db.execute("UPDATE meal_set_meals SET state='expired',updated_at=? "
               "WHERE state IN ('held','suspended') AND expires_at<=? "
               "AND commitment_id IN (SELECT commitment_id FROM meal_set_reservations "
               "WHERE audience=? AND state='expired')", (now, now, audience))
    return {"expired": result.rowcount, "through": now}


def board(db, data):
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    limit = integer(data.get("limit", 50), "limit", 1, 100)
    rows = db.execute(
        "SELECT * FROM meal_set_reservations WHERE audience=? ORDER BY created_at DESC,commitment_id LIMIT ?",
        (audience, limit),
    ).fetchall()
    report = []
    for row in rows:
        record = dict(row)
        entry = ticket(db, record["commitment_id"], audience, now)
        report.append({key: entry[key] for key in
                       ("commitment_id", "plan_id", "state", "effective_state", "request_revision",
                        "units", "created_at", "expires_at", "updated_at", "family_count",
                        "score", "meal_states", "occupancy", "meals")})
    return {"audience": audience, "at": now, "sets": report}
