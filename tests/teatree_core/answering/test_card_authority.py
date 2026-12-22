"""Who may answer a question is one decision: the Slack reply and the MCP call ask it and get the same answer."""

from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from teatree.core.gates.issue_coverage import IssueRead
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, OperatorIdentity, Session, Task, Ticket
from teatree.core.operator_auth.dashboard_roles import DashRole, grant
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer, is_question_addressee
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.mcp.access import Caller, CallerKind, Subject, SubjectKind, ownership_refusal
from teatree.ops.models.operator import Operator, OperatorRole
from teatree.types import AskerLevel
from tests._merge_chain_fixtures import planned_ticket
from tests._moved_suite import built_in_overlay
from tests.factories import TaskFactory, TicketFactory

_OWNER_SLACK = "U0OWNER"


def _person(username: str, slack_id: str, *, admin: bool = False) -> Caller:
    user = get_user_model().objects.create(username=username, is_superuser=admin, is_staff=admin)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=username)
    OperatorIdentity.objects.create(user=user, platform="slack", handle=slack_id)
    role = AskerLevel.ADMIN if admin else AskerLevel.COLLEAGUE
    return Caller(f"gitlab:{username}", role, CallerKind.PERSON, "test")


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.user_id = _OWNER_SLACK
    return backend


def _question_on(ticket: Ticket) -> DeferredQuestion:
    task: Task = TaskFactory(ticket=ticket)
    return DeferredQuestion.objects.create(question="which way?", audience="internal", parked_task=task)


class TestTheSlackReplyAndTheMcpCallAskTheSameQuestion(TestCase):
    def setUp(self) -> None:
        self.bo = _person("bo", "U0BO")
        self.cy = _person("cy", "U0CY")
        self.amy = _person("amy", "U0AMY", admin=True)

    def asked_over_slack(self, question: DeferredQuestion, slack_id: str) -> bool:
        return is_question_addressee(question, slack_id, _backend())

    def asked_over_mcp(self, question: DeferredQuestion, caller: Caller) -> bool:
        subject = Subject(SubjectKind.QUESTION, str(question.pk))
        return not ownership_refusal(caller, subject)

    def test_the_person_who_asked_for_the_ticket_answers_it_on_both_and_another_registered_person_does_not(
        self,
    ) -> None:
        for requester in ("gitlab:bo", "slack:U0BO"):
            with self.subTest(requester=requester):
                question = _question_on(TicketFactory(requested_by=requester))

                assert self.asked_over_slack(question, "U0BO") is self.asked_over_mcp(question, self.bo) is True
                assert self.asked_over_slack(question, "U0CY") is self.asked_over_mcp(question, self.cy) is False

    def test_an_unregistered_person_and_a_ticket_nobody_asked_for_stay_closed_on_both(self) -> None:
        asked_by_nobody = _question_on(TicketFactory(requested_by=""))
        asked_by_bo = _question_on(TicketFactory(requested_by="gitlab:bo"))
        stranger = Caller("gitlab:stranger", AskerLevel.UNKNOWN, CallerKind.PERSON, "test")

        assert self.asked_over_slack(asked_by_bo, "U0STRANGER") is self.asked_over_mcp(asked_by_bo, stranger) is False
        assert self.asked_over_slack(asked_by_nobody, "U0BO") is self.asked_over_mcp(asked_by_nobody, self.bo) is False

    def test_a_card_raised_for_the_whole_factory_is_an_admin_s_and_never_its_ticket_requester_s(self) -> None:
        card = _question_on(TicketFactory(requested_by="gitlab:bo"))
        DeferredQuestion.objects.filter(pk=card.pk).update(dedupe_marker="credentials:rotate")
        card.refresh_from_db()

        assert self.asked_over_slack(card, "U0BO") is self.asked_over_mcp(card, self.bo) is False
        assert self.asked_over_mcp(card, self.amy) is True

    def test_a_decision_the_owner_keeps_is_not_a_requester_s_to_answer(self) -> None:
        ticket = TicketFactory(requested_by="gitlab:bo")
        question = _question_on(ticket)
        DeferredQuestion.objects.filter(pk=question.pk).update(evidence={"decision": "credentials"})
        question.refresh_from_db()

        with patch("teatree.core.answering.card_authority.question_addressee") as routed:
            routed.return_value.user_id = "U0BO"
            assert self.asked_over_slack(question, "U0BO") is self.asked_over_mcp(question, self.bo) is False

    def test_an_admin_answers_any_question_over_mcp(self) -> None:
        question = _question_on(TicketFactory(requested_by="gitlab:bo"))

        assert self.asked_over_mcp(question, self.amy) is True


class TestTheSlackAddresseeCheckTakesOnlyARegisteredActivePerson(TestCase):
    def setUp(self) -> None:
        self.bo = _person("bo", "U0BO")
        _person("cy", "U0CY")
        _person("amy", "U0AMY", admin=True)

    def asks(self, question: DeferredQuestion, slack_id: str) -> bool:
        return is_question_addressee(question, slack_id, _backend())

    def test_an_id_nobody_registered_never_answers_even_when_it_is_the_recorded_requester(self) -> None:
        question = _question_on(TicketFactory(requested_by="slack:U0STRANGER"))

        assert self.asks(question, "U0STRANGER") is False

    def test_a_deactivated_person_no_longer_answers_their_own_ticket(self) -> None:
        question = _question_on(TicketFactory(requested_by="gitlab:bo"))
        assert self.asks(question, "U0BO") is True

        get_user_model().objects.filter(username="bo").update(is_active=False)

        assert self.asks(question, "U0BO") is False

    def test_a_registered_colleague_answers_their_own_card_and_not_another_s(self) -> None:
        own = _question_on(TicketFactory(requested_by="gitlab:bo"))
        another = _question_on(TicketFactory(requested_by="gitlab:cy"))

        assert (self.asks(own, "U0BO"), self.asks(another, "U0BO")) == (True, False)

    def test_an_admin_answers_the_card_of_their_own_ticket_and_the_owner_the_card_nobody_asked_for(self) -> None:
        admin_card = _question_on(TicketFactory(requested_by="gitlab:amy"))
        nobody_card = _question_on(TicketFactory(requested_by=""))

        assert (self.asks(admin_card, "U0AMY"), self.asks(nobody_card, _OWNER_SLACK)) == (True, True)


class TestAnAnswerIsRecordedUnderTheStandingOfWhoGaveIt(TestCase):
    def setUp(self) -> None:
        _person("bo", "U0BO")
        _person("amy", "U0AMY", admin=True)

    def answered_by(self, slack_id: str) -> DeferredQuestion:
        ticket = TicketFactory(requested_by="gitlab:bo")
        card = _question_on(ticket)
        bound = BoundAnswer(question=card, answer="left", answered_by=slack_id, typed_in=TypedIn.CHAT)

        assert apply_bound_answer(bound, backend=_backend(), resume_task=False)
        card.refresh_from_db()
        ticket.refresh_from_db()
        self.ticket = ticket
        return card

    def test_a_colleague_s_answer_is_a_person_s_and_never_the_owner_channel_nor_an_acting_admin(self) -> None:
        card = self.answered_by("U0BO")

        assert card.resolved_via == DeferredQuestion.ResolvedVia.PERSON
        assert card.resolved_via not in DeferredQuestion.OWNER_CHANNELS
        assert not card.answered_on_owner_channel
        assert self.ticket.acting_admin == ""
        audit = card.audits.get(action="answered")
        assert (audit.resolver_id, audit.person) == ("person:slack:U0BO", "gitlab:bo")

    def test_an_admin_s_and_the_owner_s_answer_stay_on_the_slack_channel(self) -> None:
        for slack_id in ("U0AMY", _OWNER_SLACK):
            with self.subTest(slack_id):
                card = self.answered_by(slack_id)

                assert card.resolved_via == DeferredQuestion.ResolvedVia.SLACK
                assert card.answered_on_owner_channel


def _without_a_chat_id(handle: str) -> Client:
    user = get_user_model().objects.create(username=handle)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle)
    Operator.objects.create(gitlab_handle=handle, slack_id="", role=OperatorRole.COLLABORATOR, user=user)
    grant(user.pk, DashRole.COLLABORATOR)
    client = Client()
    client.force_login(user)
    return client


def _planning_card(ticket: Ticket) -> DeferredQuestion:
    return DeferredQuestion.record(
        "Should the export include archived entries?",
        dedupe_marker=f"planning:{ticket.pk}:archived-entries",
        task_session=Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id="planning-question"),
        card=QuestionCard(
            decision=AdminDecision.PRODUCT_SCOPE,
            checked=("The specification does not describe archived entries.",),
            blocker="The product decision is not documented.",
            why="The plan needs a provisional default for archived entries.",
            options=(
                CardOption("Exclude them", "continue without archived entries", recommended=True),
                CardOption("Include them", "include archived entries in the export"),
            ),
        ),
        composed=True,
    )


class TestTheNamedRecipientIsMatchedAsAPerson(TestCase):
    def test_the_assignee_with_no_chat_id_sees_and_answers_their_planning_card_on_the_dashboard(self) -> None:
        planner = _without_a_chat_id("planner")
        card = _planning_card(planned_ticket(Ticket.State.WORK_STARTED))
        assigned = IssueRead(payload={"state": "opened", "assignees": [{"username": "Planner"}]}, is_open=True)

        with (
            built_in_overlay(),
            patch("teatree.core.gates.issue_coverage.read_ticket_issue", return_value=assigned),
            patch("teatree.owner_asks.planning_questions.declared_identities_for_url", return_value=("factory-bot",)),
        ):
            shown = f'id="card-{card.pk}"' in planner.get(reverse("dash:inbox")).text
            status = planner.post(reverse("dash:inbox_answer", args=[card.pk]), {"choice": "Exclude them"}).status_code

        card.refresh_from_db()
        assert (shown, status, card.answer_text) == (True, 302, "Exclude them")
