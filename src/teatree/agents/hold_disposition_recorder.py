"""Record a merge-safe review's answers to the HOLD verdicts standing at its head.

A later independent ``merge_safe`` verdict clears a standing HOLD only by answering every blocking point of it.
"""

from teatree.agents.result_schema import ReviewVerdictEnvelope
from teatree.core.models import ReviewHoldDisposition, ReviewHoldDispositionError, ReviewVerdict
from teatree.core.models.review_hold_disposition import StandingHoldUnansweredError


def record_hold_dispositions(recorded: ReviewVerdict, envelope: ReviewVerdictEnvelope) -> None:
    responses = envelope.get("hold_dispositions", [])
    if responses and recorded.verdict != ReviewVerdict.Verdict.MERGE_SAFE:
        msg = "hold dispositions require a merge-safe verdict"
        raise ReviewHoldDispositionError(msg)
    if recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE:
        standing = ReviewVerdict.objects.unreconciled_holds_at(
            slug=recorded.slug, pr_id=recorded.pr_id, head_sha=recorded.reviewed_sha
        )
        missing = {hold.pk for hold in standing} - {response["hold_id"] for response in responses}
        if missing:
            raise StandingHoldUnansweredError(sorted(missing))
    for response in responses:
        hold = ReviewVerdict.objects.get(pk=response["hold_id"])
        ReviewHoldDisposition.record(hold=hold, clearing_verdict=recorded, points=response["points"])
