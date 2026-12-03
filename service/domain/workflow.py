"""Register the operator and customer entry points."""
from . import pantry_lots as supply
from . import meal_needs as profiles
from . import menu_search as selection
from . import box_pickup as commitments
from . import box_receipts as feedback


def configure(db):
    for component in (supply, profiles, selection, commitments, feedback):
        component.configure(db)


ACTIONS = {
    "publish-pantry-box": supply.publish,
    "set-pantry-status": supply.supersede,
    "pantry-box-history": supply.history,
    "inspect-supply": supply.read,
    "supply-coverage": supply.operating_summary,
    "publish-meal-needs": profiles.publish,
    "meal-needs": profiles.read,
    "open-requests": profiles.account_queue,
    "request-changes": profiles.changes,
    "recommend-pantry-box": selection.issue,
    "recommended-box": selection.read,
    "decision-drift": selection.decision_drift,
    "eligibility-summary": selection.diagnose,
    "hold-pickup": commitments.hold,
    "confirm-pickup": commitments.commit,
    "release-pickup": commitments.release,
    "pickup-ticket": commitments.read,
    "expire-holds": commitments.expire,
    "commitment-board": commitments.operation_board,
    "report-collection": feedback.record,
    "collection-report": feedback.read,
    "box-performance": feedback.summary,
    "outcome-timeline": feedback.history,
    "reconcile-outcomes": feedback.reconcile,
    "inspect-lot-safety": selection.food_screen,
}

REPLAY_ACTIONS = {
    "publish-pantry-box", "publish-meal-needs", "recommend-pantry-box", "report-collection",
}
