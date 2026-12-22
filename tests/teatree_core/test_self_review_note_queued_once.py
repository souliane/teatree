from django.test import TestCase
from django_tasks_db.models import DBTaskResult

from teatree.core.models import Ticket
from teatree.core.review.self_review_note import publish_once_committed, publish_self_review_notes


class TestTheSelfReviewNoteIsQueuedOncePerTicket(TestCase):
    def test_a_second_queue_attempt_while_one_waits_adds_no_row(self) -> None:
        ticket = Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED)

        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                publish_once_committed(int(ticket.pk))

        queued = DBTaskResult.objects.filter(
            task_path=publish_self_review_notes.module_path, args_kwargs__args__0=ticket.pk
        )
        assert queued.count() == 1
