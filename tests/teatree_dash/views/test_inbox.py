"""The inbox: a person answers their owner cards on the dashboard, with no messaging configured at all."""
# test-path: cross-cutting — a dashboard view read through the HTTP client; its imports are the core rows it seeds.

from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from teatree.core import notify
from teatree.core.answering.owner_actions import carry_out_owner_actions
from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, Session, Task, Ticket
from teatree.core.models.ticket_wanted_record import WORK_ANYWAY
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.types import TICKET_NOT_WANTED_CARD
from tests.factories import planned_ticket
from tests.teatree_dash.signed_in import signed_in


def _card(ask: str, requested_by: str, *, whole_factory: bool = False) -> DeferredQuestion:
    ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
    Ticket.objects.filter(pk=ticket.pk).update(requested_by=requested_by)
    parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    marker = "architecture:pick-a-store" if whole_factory else ""
    return DeferredQuestion.objects.create(
        question=ask, audience=DeferredQuestion.Audience.ADMIN_QUESTION, parked_task=parked, dedupe_marker=marker
    )


def _page(client: Client) -> str:
    page = client.get(reverse("dash:inbox"))
    assert page.status_code == 200
    return page.text


def _shown(client: Client) -> set[int]:
    page = _page(client)
    return {pk for pk in DeferredQuestion.objects.values_list("pk", flat=True) if f'id="card-{pk}"' in page}


def _answer(client: Client, card: DeferredQuestion, text: str) -> int:
    return client.post(reverse("dash:inbox_answer", args=[card.pk]), {"answer": text}).status_code


def _choose(client: Client, card: DeferredQuestion, label: str) -> int:
    return client.post(reverse("dash:inbox_answer", args=[card.pk]), {"choice": label}).status_code


def _waiver_card(ticket: Ticket) -> DeferredQuestion:
    call_command("ticket", "merge-item-waive", str(ticket.pk), "--item", "test_value", "--reason", "three rounds")
    return DeferredQuestion.objects.get(evidence__contains={"action": {"target": str(ticket.pk)}})


def _answered(card: DeferredQuestion) -> tuple[str, str, str, str]:
    card.refresh_from_db()
    audit = DeferredQuestionAudit.objects.get(question=card, action="answered")
    return card.answer_text, card.resolved_via, audit.person, audit.resolver_id


class TestTheInboxAnswersCardsWithoutAnyChat(TestCase):
    def setUp(self) -> None:
        assert notify.resolve_owner_dm_backend()[0] is None

    def test_what_the_coordinator_asks_is_shown_and_answered_and_what_another_run_asks_is_not(self) -> None:
        amy = signed_in("amy", DashRole.ADMIN)
        asked = {phase: _card(f"May I go on with {phase}?", "gitlab:amy") for phase in ("coordinating", "coding")}
        for phase, card in asked.items():
            Task.objects.filter(pk=card.parked_task_id).update(phase=phase)
        DeferredQuestion.objects.update(audience=DeferredQuestion.Audience.INTERNAL)

        assert _shown(amy) == {asked["coordinating"].pk}
        assert _answer(amy, asked["coding"], "Yes") == 403
        assert _answer(amy, asked["coordinating"], "Yes, go on") == 302
        assert _answered(asked["coordinating"])[0] == "Yes, go on"

    def test_a_colleague_sees_only_the_card_of_their_own_ticket_with_its_trail_and_answers_it_here(self) -> None:
        bo = signed_in("bo", DashRole.COLLABORATOR)
        mine = _card("Which way for my ticket?", "gitlab:bo")
        theirs = _card("Which way for Amy's ticket?", "gitlab:amy")
        everyone = _card("Which store for the factory?", "gitlab:bo", whole_factory=True)

        assert _shown(bo) == {mine.pk}
        dismiss_each([mine.pk], reason="not now", resolver_id="", direct_owner=True, dispatched=False)
        DeferredQuestion.objects.reopen_dismissed(mine.pk, reason="dismissed by mistake", by="gitlab:amy")
        assert "Set aside: not now" in _page(bo)
        assert "Asked again: dismissed by mistake" in _page(bo)
        assert _answer(bo, mine, "Go left") == 302

        assert _answered(mine) == ("Go left", DeferredQuestion.ResolvedVia.PERSON, "gitlab:bo", "person:gitlab:bo")
        assert _shown(bo) == set()
        assert (_answer(bo, theirs, "Go left"), _answer(bo, everyone, "Go left")) == (403, 403)
        assert all(card.is_pending for card in DeferredQuestion.objects.filter(pk__in=[theirs.pk, everyone.pk]))

    def test_an_admin_answers_a_card_raised_for_the_whole_factory_and_its_parked_task_resumes(self) -> None:
        amy = signed_in("amy", DashRole.ADMIN)
        everyone = _card("Which store for the factory?", "gitlab:bo", whole_factory=True)

        assert everyone.pk in _shown(amy)
        assert _answer(amy, everyone, "Go left") == 302

        assert _answered(everyone) == (
            "Go left",
            DeferredQuestion.ResolvedVia.OPERATOR,
            "gitlab:amy",
            "operator:gitlab:amy",
        )
        assert "Go left" in Task.objects.get(parent_task=everyone.parked_task).execution_reason

    def test_a_colleagues_answer_that_only_an_admin_may_apply_puts_the_card_back_before_an_admin_with_its_trail(
        self,
    ) -> None:
        bo, amy = signed_in("bo", DashRole.COLLABORATOR), signed_in("amy", DashRole.ADMIN)
        card = _card("Close it as done, or work on it?", "gitlab:bo")
        marker = f"{TICKET_NOT_WANTED_CARD}{card.parked_task.ticket_id}"
        DeferredQuestion.objects.filter(pk=card.pk).update(dedupe_marker=marker)

        assert _answer(bo, card, WORK_ANYWAY) == 302
        assert _answer(bo, card, WORK_ANYWAY) == 302

        card.refresh_from_db()
        assert (card.is_pending, card.applied_at) == (True, None)
        assert card.pk in _shown(amy)
        assert list(card.audits.filter(action="not_applied").values_list("note", flat=True)) == [
            "answered by a non-admin, not applied"
        ]
        answers = card.audits.filter(action="answered").values_list("resolver_id", "answer_text")
        assert list(answers) == [("person:gitlab:bo", WORK_ANYWAY)] * 2

    def test_every_person_also_talks_to_the_coordinator_here(self) -> None:
        conversations = reverse("dash:conversations")

        assert conversations in signed_in("amy", DashRole.ADMIN).get(reverse("dash:inbox")).text
        assert conversations in signed_in("bo", DashRole.COLLABORATOR).get(reverse("dash:inbox")).text

    def test_an_admin_taps_an_action_card_button_here_and_the_action_runs_as_after_a_chat_tap(self) -> None:
        amy, bo = signed_in("amy", DashRole.ADMIN), signed_in("bo", DashRole.COLLABORATOR)
        ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED)
        Ticket.objects.filter(pk=ticket.pk).update(requested_by="gitlab:bo")
        card = _waiver_card(ticket)

        assert (card.pk in _shown(amy), card.pk in _shown(bo)) == (True, False)
        assert f'id="answer-{card.pk}"' not in _page(amy)
        assert (_answer(amy, card, "Accept"), _choose(bo, card, "Accept"), _choose(amy, card, "Maybe")) == (403,) * 3
        assert _choose(amy, card, "Accept") == 302
        assert carry_out_owner_actions() == [f"carried out {card.pk}"]

        ticket.refresh_from_db()
        assert ticket.extra["merge_item_waivers"]["test_value"]["waived_by"] == "operator:gitlab:amy"
