"""A merge request the factory or the owner authored is reviewed and judged even when no author ticket owns it.

The start gate let a review with no author ticket start only when the review admission had classed it as a
colleague's request, so the review and the merge critic of our own ticketless merge requests were refused before
they started, every tick.
"""

import pytest
from django.test import TestCase

from teatree.core.models import CriticDispatch, Task, Ticket
from teatree.core.models.ticket_start_record import start_refusal
from teatree.loop.dispatch import DispatchAction
from teatree.loop.persistence_self_pr_review import handle_self_pr_review
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher

pytestmark = pytest.mark.real_start_gate

SLUG = "acme/factory"
PR_ID = 77
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}"
HEAD = "f" * 40


def _arm(*, own: bool) -> bool:
    return AutoReviewTaskDispatcher(own_merge_request=own).enqueue(
        slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=PR_URL, overlay="acme"
    )


class TestOwnMergeRequestReviewStarts(TestCase):
    def test_the_self_review_of_a_ticketless_own_merge_request_gets_its_task(self) -> None:
        action = DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail="self-PR review",
            payload={"slug": SLUG, "pr_id": PR_ID, "head_sha": HEAD, "pr_url": PR_URL, "overlay": "acme"},
        )

        task = handle_self_pr_review(action)

        assert task is not None
        assert task.phase == "reviewing"

    def test_an_armed_review_of_our_own_ticketless_merge_request_gets_its_task(self) -> None:
        assert _arm(own=True) is True
        assert Task.objects.filter(ticket__issue_url=PR_URL, phase="reviewing").count() == 1

    def test_a_review_of_a_bot_merge_request_that_is_not_ours_still_waits_for_an_author_ticket(self) -> None:
        assert _arm(own=False) is False
        assert not Task.objects.filter(ticket__issue_url=PR_URL).exists()


class TestOwnMergeRequestCriticStarts(TestCase):
    def test_the_merge_critic_on_our_own_merge_request_review_ticket_is_queued(self) -> None:
        _arm(own=True)
        ticket = Ticket.objects.get(issue_url=PR_URL)

        row = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=HEAD, contract="judge the merge")

        assert start_refusal(ticket, phase="critic_reviewing") is None
        assert row is not None
        assert row.task is not None

    def test_the_merge_critic_on_an_unclassed_review_ticket_is_refused(self) -> None:
        ticket = Ticket.objects.create(issue_url=PR_URL, role=Ticket.Role.REVIEWER, overlay="acme")

        assert CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=HEAD, contract="judge") is None
        assert "is a review" in (start_refusal(ticket, phase="critic_reviewing") or "")
