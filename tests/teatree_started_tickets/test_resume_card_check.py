"""A card asking to carry on a stopped ticket waits for the check before asking, and shows its branch work."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents.reactive_envelope_recorders import record_reactive_envelopes
from teatree.core.intake import ticket_assessment_facts
from teatree.core.modelkit.phases import TICKET_ASSESSING_PHASE
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.core.models.ticket_wanted_record import WantedVerdict, stored_verdict
from teatree.started_tickets import asks, cards, delivery, ladder
from teatree.started_tickets.evidence import Answer, Finding
from teatree.started_tickets.verdict import Kind, Verdict
from tests._issue_forge import IssueForge, merge_request, record_closing_verdict
from tests.factories import record_test_plan

pytestmark = pytest.mark.real_ticket_assessment

ISSUE = "https://gitlab.com/example-group/client/-/work_items/1"
BRANCH = "ac-client-1-login-form"


def _halted_ticket() -> tuple[Ticket, TaskAttempt]:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.CODED,
        overlay="t3-teatree",
        issue_url=ISSUE,
        short_description="Fix the login page",
        repos=["example-group/client"],
        extra={"branch": BRANCH},
    )
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="testing"), phase="testing"
    )
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
    attempt = TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="a test failed")
    TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - dt.timedelta(minutes=5))
    record_test_plan(ticket)
    return ticket, attempt


class TestTheResumeCard(TestCase):
    def test_a_stopped_ticket_with_an_old_branch_is_asked_about_with_its_branch_work(self) -> None:
        ticket, halted = _halted_ticket()
        forge = IssueForge(
            branches={("example-group/client", BRANCH): [("Fix the email check of the form", "2026-11-10T09:00:00Z")]}
        )
        provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: forge)
        verdict = Verdict(ticket, Kind.HALTED, "it stopped again", "testing", anchor_pk=halted.pk)
        answer = {
            "verdict": "WORK",
            "still_needed": "partly",
            "done": ["rework the form, see !121"],
            "missing": ["the error message"],
            "blockers": [],
        }

        with (
            patch.object(ticket_assessment_facts, "get_backend_provider", return_value=provider),
            patch("teatree.started_tickets.delivery.forge_finding", return_value=Finding("forge", Answer.UNKNOWN)),
        ):
            first = ladder.ask(verdict, asks.AskKind.HALT, problem="it stopped again")
            [check] = Task.objects.filter(ticket=ticket, phase=TICKET_ASSESSING_PHASE)
            record_reactive_envelopes(
                check, {"summary": "checked", "ticket_assessment": answer}, phase=TICKET_ASSESSING_PHASE
            )
            Task.objects.filter(pk=check.pk).update(status=Task.Status.COMPLETED)
            ladder.ask(verdict, asks.AskKind.HALT, problem="it stopped again")

        assert first.startswith("not asked yet")
        card = DeferredQuestion.objects.get(dedupe_marker=asks.ask_marker(ticket, asks.AskKind.HALT, halted.pk))
        checked = " | ".join(card.evidence["checked"])
        assert "Mostly done since 10 November 2026, on a branch not yet merged" in checked
        assert "rework" not in checked.casefold()
        assert "Missing: the error message" in checked


class TestTheDefaultAnswerChecksFirst(TestCase):
    """The default answer of a card raised before its evidence was read checks the ticket before the work goes on."""

    def _stopped(self) -> tuple[Ticket, asks.Ask]:
        ticket, halted = _halted_ticket()
        approve_start(ticket, by="admin", source=StartSource.CARD)
        question = asks.record_ask(ticket, asks.AskKind.CANCEL, anchor_pk=halted.task_id, problem="the step stopped")
        ask = asks.parse_ask(question)
        assert ask is not None
        return ticket, ask

    def _take_over(self, forge: IssueForge, **answer: object) -> tuple[Ticket, str, str]:
        ticket, ask = self._stopped()
        provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: forge)
        with (
            patch.object(ticket_assessment_facts, "get_backend_provider", return_value=provider),
            patch("teatree.started_tickets.delivery.forge_finding", return_value=Finding("forge", Answer.UNKNOWN)),
        ):
            first = cards.take_over_card(ask, delivery.gather(ticket))
            [check] = Task.objects.filter(ticket=ticket, phase=TICKET_ASSESSING_PHASE)
            record_reactive_envelopes(
                check, {"summary": "checked", "ticket_assessment": answer}, phase=TICKET_ASSESSING_PHASE
            )
            Task.objects.filter(pk=check.pk).update(status=Task.Status.COMPLETED)
            then = cards.take_over_card(ask, delivery.gather(ticket))
        ticket.refresh_from_db()
        return ticket, first, then

    def test_a_weeks_old_branch_holding_the_fix_is_told_when_the_work_goes_on(self) -> None:
        forge = IssueForge(
            branches={("example-group/client", BRANCH): [("Fix the email check of the form", "2026-11-10T09:00:00Z")]}
        )

        ticket, first, then = self._take_over(
            forge, verdict="ALREADY_DONE", still_needed="no", done=["the branch holds the fix"], missing=[], blockers=[]
        )

        assert "waits for the check" in first
        assert "waits for the check" not in then
        assert "asked question" not in then
        context = ticket.context
        opened, found, closed = (
            context.index("<<<"),
            context.index("Mostly done since 10 November 2026, on a branch not yet merged"),
            context.rindex("<<<END"),
        )
        assert "Check before carrying on: unknown; what it found:" in context
        assert "Missing: proof that the outstanding work was delivered." in context
        assert opened < found < closed

    def test_work_a_closing_merged_merge_request_delivered_is_held_for_the_card(self) -> None:
        closing = merge_request(
            "https://gitlab.com/example-group/client/-/merge_requests/3",
            state="merged",
            author="colleague",
            repo="example-group/client",
            closes=True,
        )

        _ticket, _first, then = self._take_over(
            IssueForge(related=[closing]),
            verdict="ALREADY_DONE",
            still_needed="no",
            done=["merged"],
            missing=[],
            blockers=[],
        )

        assert then.startswith("asked question")
        [card] = DeferredQuestion.pending().filter(dedupe_marker__startswith=asks.ASK_PREFIX)
        assert card.evidence["checked"][1].startswith("Already done")


def _answered(text: str, via: str) -> DeferredQuestion:
    return DeferredQuestion(question="What should happen next?", answer_text=text, resolved_via=via)


class TestOnlyAnAdminsOwnAnswerOverrulesTheCheck:
    @pytest.mark.parametrize("text", ["resume", "try again, building on what exists"])
    def test_an_admin_typing_an_answer_that_carries_on_through_slack_overrules(self, text: str) -> None:
        answer = asks.read_answer(text)
        assert answer is not None

        assert ladder.admin_carries_on(answer, _answered(text, DeferredQuestion.ResolvedVia.SLACK))

    @pytest.mark.parametrize("via", [DeferredQuestion.ResolvedVia.POLICY, DeferredQuestion.ResolvedVia.AGENT])
    def test_a_default_or_the_factorys_own_answer_never_overrules(self, via: str) -> None:
        assert not ladder.admin_carries_on(asks.Answer.RESUME, _answered("resume", via))

    @pytest.mark.parametrize("text", ["investigate", "ignore"])
    def test_an_answer_that_does_not_resume_or_plan_the_work_never_overrules(self, text: str) -> None:
        answer = asks.read_answer(text)
        assert answer is not None

        assert not ladder.admin_carries_on(answer, _answered(text, DeferredQuestion.ResolvedVia.SLACK))


class TestAnAdminsResumeCarriesTheWorkOn(TestCase):
    def test_an_admins_typed_resume_overrules_a_confirmed_verdict_and_resumes(self) -> None:
        ticket, halted = _halted_ticket()
        approve_start(ticket, by="admin", source=StartSource.CARD)
        record_closing_verdict(ticket, WantedVerdict(verdict="ALREADY_DONE", reason="merged", key="k", confirmed=True))
        card = asks.record_ask(ticket, asks.AskKind.CANCEL, anchor_pk=halted.task_id, problem="the step stopped")
        DeferredQuestion.objects.filter(pk=card.pk).update(
            answer_text="resume", resolved_via=DeferredQuestion.ResolvedVia.SLACK, answered_at=timezone.now()
        )
        card.refresh_from_db()

        outcome = ladder.apply_answer(ticket, "resume", phase="testing", source=card)

        ticket.refresh_from_db()
        assert stored_verdict(ticket).overruled_by == f"question #{card.pk}"
        assert outcome.startswith("resumed testing")
