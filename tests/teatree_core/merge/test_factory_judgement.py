"""A merge no person cleared rests on the review and the critic the factory itself dispatched for the head."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.gates.critic_gate import record_returned_critic_verdict
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.uncleared_merge import merge_without_clear
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.critic_dispatch import CriticDispatch
from teatree.core.models.critic_verdict import CriticVerdict
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.utils.pr_ref import PrRef
from tests.teatree_core.conftest import record_owned_pr_for_test, seed_merge_safe_verdict

SLUG = "acme/shop-cart"
HEAD = "c" * 40
MERGED = "d" * 40
REF = PrRef(slug=SLUG, pr_id=31)
_CLEAN_ITEMS = [
    {"slug": slug, "status": "pass", "verified": True, "citation": "tests/test_cart.py::test_total"}
    for slug in ("test_value", "cleanliness")
]


def _merge(*, refused: str = "") -> None:
    with (
        patch("teatree.core.merge.uncleared_merge.execute_bound_merge", return_value=MERGED) as merge,
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref") as query,
    ):
        query.return_value.required_checks_status.return_value = "green"
        query.return_value.backend.current_user.return_value = "merge-bot"
        if not refused:
            assert merge_without_clear(ref=REF, expected_head_oid=HEAD) == MERGED
            return
        with pytest.raises(MergePreconditionError, match=refused):
            merge_without_clear(ref=REF, expected_head_oid=HEAD)
        merge.assert_not_called()


def _merge_safe(task: Task | None) -> ReviewVerdict:
    return ReviewVerdict.record(
        pr_id=REF.pr_id,
        slug=SLUG,
        reviewed_sha=HEAD,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity="cold-reviewer-1",
        task=task,
    )


class TestFactoryJudgement(TestCase):
    def setUp(self) -> None:
        self.ticket = record_owned_pr_for_test(slug=SLUG, pr_id=REF.pr_id, head_sha=HEAD)

    def test_the_factory_dispatched_review_and_critic_merge(self) -> None:
        seed_merge_safe_verdict(slug=SLUG, pr_id=REF.pr_id, sha=HEAD)
        _merge()

    def test_a_review_recorded_by_hand_does_not_merge(self) -> None:
        _merge_safe(task=None)
        _merge(refused="no merge-safe review the factory dispatched")

    def test_a_review_returned_by_a_task_another_run_queued_does_not_merge(self) -> None:
        reviewer = Ticket.objects.create(
            overlay="t3-teatree", issue_url=f"https://gitlab.com/{SLUG}/-/merge_requests/31", role=Ticket.Role.REVIEWER
        )
        session = Session.objects.create(ticket=reviewer, agent_id="phase-handoff")
        queued = Task.objects.create(
            ticket=reviewer, session=session, phase="reviewing", execution_reason="look at the cart"
        )
        _merge_safe(task=queued)
        _merge(refused="no merge-safe review the factory dispatched")

    def test_a_critic_recorded_by_hand_does_not_merge(self) -> None:
        seed_merge_safe_verdict(slug=SLUG, pr_id=REF.pr_id, sha=HEAD)
        CriticVerdict.record_from_envelope(
            ticket=self.ticket,
            transition="merge",
            head_sha=HEAD,
            envelope={"grader_identity": "cold-reviewer-1", "items": _CLEAN_ITEMS},
        )
        _merge(refused="not returned by a critic the factory dispatched")


class TestRecordersKeepTheTask(TestCase):
    def test_a_dispatched_critic_verdict_names_its_task(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=HEAD, contract="judge")
        assert dispatch is not None
        assert dispatch.task is not None
        error = record_returned_critic_verdict(
            dispatch.task, {"critic_verdict": {"grader_identity": "cold-reviewer-1", "items": _CLEAN_ITEMS}}
        )
        assert error == ""
        recorded = CriticVerdict.objects.get(ticket=ticket, head_sha=HEAD)
        assert recorded.task_id == dispatch.task.pk
