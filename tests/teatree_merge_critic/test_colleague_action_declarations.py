"""Every overlay scanner that can reach a colleague declares the preset action it performs."""

import pytest

from teatree.approvals.owner_reviewer import OwnerReviewerScanner
from teatree.colleague_review.review_rerequest import ReviewReRequestScanner
from teatree.core.colleague_actions import colleague_action
from teatree.merge_critic.critic_first_run import CriticFirstRunDigestScanner
from teatree.merge_gates.own_mr_merge import OwnMrMergeScanner
from teatree.started_tickets.intake_notice import IntakeNoticeScanner
from teatree.ticket_intake.factory_presence import FactoryPresenceScanner

_DECLARED = {
    ReviewReRequestScanner: "review_request_resume_post",
    OwnMrMergeScanner: "own_mr_merge",
    OwnerReviewerScanner: "colleague_pr_review",
    FactoryPresenceScanner: None,
    IntakeNoticeScanner: "ticket_note",
    CriticFirstRunDigestScanner: None,
}


@pytest.mark.parametrize(
    ("scanner", "action"), list(_DECLARED.items()), ids=lambda value: getattr(value, "__name__", str(value))
)
def test_the_scanner_declares_its_action(scanner: type, action: str | None) -> None:
    assert scanner.colleague_action == action


@pytest.mark.parametrize(
    "scanner", [s for s, action in _DECLARED.items() if action is not None], ids=lambda s: s.__name__
)
def test_a_declared_action_is_in_the_registry(scanner: type) -> None:
    assert colleague_action(scanner.colleague_action) is not None
