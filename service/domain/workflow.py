"""Register the operator and customer entry points."""
from . import kit_inventory as supply
from . import event_needs as profiles
from . import packing as selection
from . import checkout as commitments
from . import return_checks as feedback


def configure(db):
    for component in (supply, profiles, selection, commitments, feedback):
        component.configure(db)


ACTIONS = {
    "publish-kit": supply.publish,
    "set-kit-status": supply.supersede,
    "kit-history": supply.history,
    "inspect-supply": supply.read,
    "supply-coverage": supply.operating_summary,
    "publish-event-needs": profiles.publish,
    "event-needs": profiles.read,
    "open-requests": profiles.account_queue,
    "request-changes": profiles.changes,
    "recommend-kit": selection.issue,
    "kit-recommendation": selection.read,
    "decision-drift": selection.decision_drift,
    "eligibility-summary": selection.diagnose,
    "hold-checkout": commitments.hold,
    "confirm-checkout": commitments.commit,
    "release-checkout": commitments.release,
    "checkout-ticket": commitments.read,
    "expire-holds": commitments.expire,
    "commitment-board": commitments.operation_board,
    "report-return": feedback.record,
    "return-check": feedback.read,
    "kit-performance": feedback.summary,
    "outcome-timeline": feedback.history,
    "reconcile-outcomes": feedback.reconcile,
    "preview-packing": selection.packing_preview,
}

REPLAY_ACTIONS = {
    "publish-kit", "publish-event-needs", "recommend-kit", "report-return",
}
