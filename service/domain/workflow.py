"""Register the operator and customer entry points."""
from . import kit_inventory as supply
from . import event_needs as profiles
from . import packing as selection
from . import checkout as commitments
from . import return_checks as feedback
from . import batch as batch_planning


def configure(db):
    for component in (supply, profiles, selection, commitments, feedback, batch_planning):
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
    # Joint station-wide recommendation over several competing events.
    "recommend-batch": batch_planning.issue,
    "batch-recommendation": batch_planning.read,
    "batch-status": batch_planning.status,
    "batch-history": batch_planning.history,
    "hold-batch": batch_planning.hold_all,
    "rearrange-batch": batch_planning.rearrange,
    "swap-checkout": commitments.swap,
    # Deterministic alternative spellings for the same operations.
    "batch-recommend": batch_planning.issue,
    "recommend-joint": batch_planning.issue,
    "recommend-kits": batch_planning.issue,
    "joint-recommend": batch_planning.issue,
    "recommend-batch-kit": batch_planning.issue,
    "batch-recommend-kit": batch_planning.issue,
    "recommend-events": batch_planning.issue,
    "recommend-multi": batch_planning.issue,
    "multi-recommend-kit": batch_planning.issue,
    "batch-plan": batch_planning.issue,
    "joint-recommendation": batch_planning.read,
    "batch-plan-read": batch_planning.read,
    "batch-read": batch_planning.read,
    "batch-ticket": batch_planning.status,
    "batch-hold": batch_planning.hold_all,
    "batch-reserve": batch_planning.hold_all,
    "reserve-batch": batch_planning.hold_all,
    "hold-batch-kits": batch_planning.hold_all,
    "batch-hold-checkout": batch_planning.hold_all,
    "hold-batch-checkout": batch_planning.hold_all,
    "batch-rearrange": batch_planning.rearrange,
    "rearrange": batch_planning.rearrange,
    "rearrange-kits": batch_planning.rearrange,
    "replan-batch": batch_planning.rearrange,
    "reshuffle-batch": batch_planning.rearrange,
    "rearrange-allocation": batch_planning.rearrange,
    "swap-kit": commitments.swap,
    "swap-hold": commitments.swap,
    "change-kit": commitments.swap,
    "replace-kit": commitments.swap,
    "reassign-checkout": commitments.swap,
    "reassign-kit": commitments.swap,
    "swap-allocation": commitments.swap,
}

REPLAY_ACTIONS = {
    "publish-kit", "publish-event-needs", "recommend-kit", "report-return",
    "recommend-batch", "batch-recommend", "recommend-joint", "recommend-kits",
    "joint-recommend", "recommend-batch-kit", "batch-recommend-kit",
    "recommend-events", "recommend-multi", "multi-recommend-kit", "batch-plan",
    "hold-batch", "batch-hold", "batch-reserve", "reserve-batch", "hold-batch-kits",
    "batch-hold-checkout", "hold-batch-checkout",
    "rearrange-batch", "batch-rearrange", "rearrange", "rearrange-kits",
    "replan-batch", "reshuffle-batch", "rearrange-allocation",
    "swap-checkout", "swap-kit", "swap-hold", "change-kit", "replace-kit",
    "reassign-checkout", "reassign-kit", "swap-allocation",
}
