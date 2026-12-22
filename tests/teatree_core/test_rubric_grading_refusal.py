"""The grading review a ticket's state refuses is skipped, not raised through the merge path that asked for it."""

from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.review.rubric_grading import GradedHead, queue_head_grading
from tests.teatree_agents.test_review_envelope_recorder import _AC, _HEAD, _PR_ID, _PR_URL, _SLUG, _author_ticket


class TestAGradingReviewTheTicketStateRefusesIsSkipped(TestCase):
    def test_a_finished_ticket_queues_no_grading_review_and_raises_nothing(self) -> None:
        ticket = _author_ticket(criteria=_AC)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)
        ticket.refresh_from_db()

        queued = queue_head_grading(ticket, GradedHead(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD, pr_url=_PR_URL))

        assert queued is False
        assert not ticket.tasks.filter(phase="reviewing").exists()

    def test_an_open_review_ticket_still_queues_it(self) -> None:
        ticket = _author_ticket(criteria=_AC)

        queued = queue_head_grading(ticket, GradedHead(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD, pr_url=_PR_URL))

        assert queued is True
        assert ticket.tasks.filter(phase="reviewing").count() == 1
