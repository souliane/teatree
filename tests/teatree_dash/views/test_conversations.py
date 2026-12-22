"""Each person talks to the coordinator from the dashboard, as themselves, on an instance with no chat connector."""
# test-path: cross-cutting — a dashboard view read through the HTTP client; its imports are the core rows it seeds.

import pytest
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from teatree.agents.owner_answer import post_owner_answer
from teatree.config.resolution import resolved_overlay_name
from teatree.core.answering.admin_message_start import AdminStartRefusedError, StartStatus, start_tickets
from teatree.core.backend_factory import configured_messaging_from_overlay
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import PendingChatInjection, SessionCommand, Task, Ticket
from teatree.core.models.thread_binding import slack_command_id
from teatree.core.models.ticket_start_record import start_approval
from teatree.core.operator_auth.dashboard_roles import DashRole, grant
from teatree.core.owner_order import owner_order
from teatree.loops import timer_reconciler
from tests.teatree_dash.signed_in import signed_in

_QUESTION = "Which tickets wait for a review?"
_ANSWER = "Two wait: the import fix and the release note."
_ADMIN_QUESTION = "Which release goes out first?"
_ISSUE = "https://github.com/acme/shop/issues/7"
_PULL_REQUEST = "https://github.com/acme/shop/pull/8"


class TestEachPersonTalksToTheCoordinatorFromTheDashboard(TestCase):
    def setUp(self) -> None:
        assert configured_messaging_from_overlay(resolved_overlay_name(None) or None) is None

    def _say(self, client: Client, text: str, thread: str = "") -> int:
        with self.captureOnCommitCallbacks() as wakes:
            sent = client.post(
                reverse("dash:conversation_say"), {"text": text, "thread": thread}, HTTP_HX_REQUEST="true"
            )
        if sent.status_code == 200:
            assert timer_reconciler.wake_slack_answer.enqueue in wakes
        return sent.status_code

    def test_a_colleague_writes_as_themselves_and_reads_only_their_own_conversation(self) -> None:
        amy = signed_in("amy", DashRole.ADMIN)
        bo = signed_in("bo", DashRole.COLLABORATOR)
        assert (self._say(amy, _ADMIN_QUESTION), self._say(bo, _QUESTION)) == (200, 200)

        timer_reconciler.wake_slack_answer.func()

        asked = PendingChatInjection.objects.get(text=_QUESTION)
        assert (asked.user_id, PendingChatInjection.objects.get(text=_ADMIN_QUESTION).user_id) == (
            "gitlab:bo",
            "gitlab:amy",
        )
        [task] = [
            task for task in Task.objects.filter(phase=COORDINATING_PHASE) if _QUESTION in task.slack_origin["question"]
        ]
        assert post_owner_answer(task, _ANSWER)
        page = bo.get(reverse("dash:conversations")).text
        assert page.index(_QUESTION) < page.index(_ANSWER)
        assert _ADMIN_QUESTION not in page
        assert _ADMIN_QUESTION in amy.get(reverse("dash:conversations")).text
        assert (
            self._say(bo, "May I join?", thread=PendingChatInjection.objects.get(text=_ADMIN_QUESTION).slack_ts) == 403
        )

    def test_an_admin_message_starts_the_coordinator_with_admin_standing(self) -> None:
        amy = signed_in("amy", DashRole.ADMIN)
        assert self._say(amy, _ADMIN_QUESTION) == 200

        timer_reconciler.wake_slack_answer.func()

        [task] = Task.objects.filter(phase=COORDINATING_PHASE)
        assert _ADMIN_QUESTION in task.slack_origin["question"]

    def test_a_sign_in_that_names_no_person_cannot_write(self) -> None:
        unregistered = get_user_model().objects.create(username="cy")
        grant(unregistered.pk, DashRole.COLLABORATOR)
        nobody = Client()
        nobody.force_login(unregistered)

        assert self._say(nobody, _QUESTION) == 403
        assert not PendingChatInjection.objects.exists()

    def test_an_empty_message_is_not_recorded_and_wakes_nothing(self) -> None:
        bo = signed_in("bo", DashRole.COLLABORATOR)
        with self.captureOnCommitCallbacks() as wakes:
            bo.post(reverse("dash:conversation_say"), {"text": "  "}, HTTP_HX_REQUEST="true")

        assert (wakes, PendingChatInjection.objects.exists()) == ([], False)

    def _run_that_read(self, text: str) -> int:
        """The coordinator run the message *text* reached, claimed as the worker does."""
        timer_reconciler.wake_slack_answer.func()
        row = PendingChatInjection.objects.get(text=text)
        task = Task.objects.filter(phase=COORDINATING_PHASE).order_by("-pk")[0]
        Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)
        SessionCommand.objects.update_or_create(
            command_id=slack_command_id(row.overlay, row.channel, row.slack_ts),
            defaults={
                "task": task,
                "ticket": task.ticket,
                "text": text,
                "outcome": next(iter(SessionCommand.REACHED_THE_RUN)),
            },
        )
        return task.pk

    def test_an_admin_starts_a_ticket_in_a_reply_that_names_it_through_its_thread(self) -> None:
        ticket = Ticket.objects.create(issue_url=_ISSUE, overlay="t3-teatree", short_description="A discount")
        amy = signed_in("amy", DashRole.ADMIN)
        opening = f"What is {_ISSUE} about?"
        self._say(amy, opening)
        self._say(amy, "Start it.", thread=PendingChatInjection.objects.get(text=opening).slack_ts)

        [outcome] = start_tickets(self._run_that_read("Start it."), [_ISSUE])

        assert outcome.status is StartStatus.STARTED, outcome.detail
        ticket.refresh_from_db()
        assert ticket.acting_admin == "gitlab:amy"
        assert start_approval(ticket)["by"].startswith("admin-dashboard:gitlab:amy:")

    def test_a_colleague_starts_no_ticket(self) -> None:
        Ticket.objects.create(issue_url=_ISSUE, overlay="t3-teatree", short_description="A discount")
        text = f"Start {_ISSUE}"
        self._say(signed_in("bo", DashRole.COLLABORATOR), text)

        with pytest.raises(AdminStartRefusedError):
            start_tickets(self._run_that_read(text), [_ISSUE])

    def test_only_an_admins_order_to_merge_a_pull_request_stands(self) -> None:
        self._say(signed_in("bo", DashRole.COLLABORATOR), f"Merge {_PULL_REQUEST}")
        assert owner_order(_PULL_REQUEST) is None

        amy = signed_in("amy", DashRole.ADMIN)
        self._say(amy, f"Do not merge {_PULL_REQUEST} yet")
        assert owner_order(_PULL_REQUEST) is None

        self._say(amy, f"Merge {_PULL_REQUEST}")
        order = owner_order(_PULL_REQUEST)
        assert order is not None
        assert order.recorded_by == "gitlab:amy"
        assert owner_order("https://github.com/acme/shop/pull/9") is None
