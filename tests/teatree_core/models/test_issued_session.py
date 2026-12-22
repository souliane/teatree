from django.test import TestCase

from teatree.core.modelkit.session_ids import SERVER_SESSION_ID_RE
from teatree.core.models import IssuedSession, Session, Task
from tests.factories import planned_ticket


class TestTheWorkerIssuesEachRunItsOwnSession(TestCase):
    def test_every_issue_is_a_fresh_session_id_and_answers_for_its_own_task_only(self) -> None:
        first, second = (
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
            for ticket in (planned_ticket(), planned_ticket())
        )

        issued = [
            IssuedSession.objects.issue(first),
            IssuedSession.objects.issue(first),
            IssuedSession.objects.issue(second),
        ]

        assert len(set(issued)) == 3
        assert all(map(SERVER_SESSION_ID_RE.match, issued))
        assert IssuedSession.objects.issued_to([first]) == set(issued[:2])
