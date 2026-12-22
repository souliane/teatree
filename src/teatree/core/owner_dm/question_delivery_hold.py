"""Why a pending owner card is not in Slack yet, in words a status report can show."""

from teatree.core.modelkit.card_composition import investigation_hold, wording_failures
from teatree.core.models import DeferredQuestion
from teatree.core.notify_question_drains import NIGHT_HOLD, sending_hold

CHECK_HOLD = "held while the factory checks it first"


def delivery_hold(row: DeferredQuestion) -> str:
    """Why *row* is not in Slack yet; empty when nothing holds it and the next send takes it."""
    if row.slack_ts:
        return ""
    if investigation_hold(row.evidence):
        return CHECK_HOLD
    if row.composed_at is None:
        failures = wording_failures(row.evidence)
        if not failures:
            return ""
        return "wording failed once" if failures == 1 else f"wording failed {failures} times"
    return sending_hold(row, first_post=True)


__all__ = ["CHECK_HOLD", "NIGHT_HOLD", "delivery_hold"]
