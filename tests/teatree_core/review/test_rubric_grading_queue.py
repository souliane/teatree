from django.test import TestCase

from teatree.core.models import Session, Task
from teatree.core.review.rubric_grading import queue_grading_review
from tests.factories import RubricCriterionFactory, RubricFactory, planned_ticket

_HEAD = "a" * 40
_SLUG = "example/repo"


class TestTheGradingReviewIsOnlyAcknowledgedWhenItIsQueued(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(overlay="test")
        RubricCriterionFactory(rubric=RubricFactory(ticket=self.ticket))

    def _queue(self) -> bool:
        return queue_grading_review(self.ticket, slug=_SLUG, pr_id=7, head_sha=_HEAD, pr_url=f"{_SLUG}!7")

    def test_it_queues_one_grading_review(self) -> None:
        assert self._queue()
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1

    def test_a_review_in_flight_under_another_spelling_queues_nothing_and_is_asked_again_later(self) -> None:
        session = Session.objects.create(ticket=self.ticket, agent_id="review")
        open_review = Task.objects.create(ticket=self.ticket, session=session, phase="review")

        assert not self._queue()
        assert Task.objects.count() == 1

        Task.objects.filter(pk=open_review.pk).update(status=Task.Status.COMPLETED)
        assert self._queue()
        assert Task.objects.filter(execution_reason__startswith="rubric-grading:").count() == 1
