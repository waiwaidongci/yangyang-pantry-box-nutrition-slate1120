"""Shared capacity arithmetic for box and whole-set reservations.

The meal-set tables are optional so the supply and single-box modules stay usable
before the set component is configured.
"""


def meal_set_table(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meal_set_meals'"
    ).fetchone() is not None


def _sum(db, sql, parameters):
    if not meal_set_table(db):
        return 0
    return db.execute(sql, parameters).fetchone()[0]


def meal_set_units(db, item_id, item_revision, now, exclude_held_commitment=None):
    """Boxes an item still owes to sets: confirmed meals at any revision, plus live
    held meals from the revision still on offer. A set being replanned leaves its own
    held meals out so they can be reassigned."""
    return _sum(db, """
        SELECT coalesce(sum(m.units),0)
        FROM meal_set_meals m
        JOIN meal_set_reservations g ON g.commitment_id=m.commitment_id
        WHERE m.item_id=?
          AND m.state<>'released'
          AND (
            m.state='confirmed'
            OR (m.state='held' AND m.item_revision=? AND g.state='held' AND g.expires_at>?)
          )
          AND NOT (m.commitment_id=? AND m.state='held')
    """, (item_id, item_revision, now,
          exclude_held_commitment if exclude_held_commitment is not None else ""))


def meal_set_confirmed_units(db, item_id):
    """Confirmed set meals stay owed at their original revision."""
    return _sum(db, """
        SELECT coalesce(sum(m.units),0)
        FROM meal_set_meals m
        WHERE m.item_id=? AND m.state='confirmed'
    """, (item_id,))


def request_has_meal(db, request_id, request_revision, now):
    """Whether a request already owns a set meal. Confirmed meals always count; pending
    or suspended meals count while their reservation is live."""
    if not meal_set_table(db):
        return False
    return db.execute("""
        SELECT 1 FROM meal_set_meals m
        JOIN meal_set_reservations g ON g.commitment_id=m.commitment_id
        WHERE m.request_id=?
          AND m.state IN ('held','confirmed','suspended','expired')
          AND (
            m.state='confirmed'
            OR (g.state NOT IN ('released') AND g.expires_at>? AND m.request_revision=?)
          )
        LIMIT 1
    """, (request_id, now, request_revision)).fetchone() is not None


def publish_headers_used(db, item_id):
    """Boxes a published capacity must continue to cover: single-box confirmations and
    confirmed set meals."""
    committed = db.execute(
        "SELECT coalesce(sum(units),0) FROM box_pickup_ledger WHERE item_id=? AND state='committed'",
        (item_id,),
    ).fetchone()[0]
    return committed + meal_set_confirmed_units(db, item_id)
