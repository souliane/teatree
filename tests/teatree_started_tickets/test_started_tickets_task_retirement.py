"""A task retired as no longer needed never leaves its started ticket reading as idle to the started-tickets sweep."""

import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.task_retirement import retire_irrelevant
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.transition import TicketTransition
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.started_tickets.verdict import Context, Kind, classify

_OVERLAY = "t3-teatree"
_ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/{}"
_CAUSE = "the ticket moved on"
_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="the fixture ticket's plan"),
    integration_seams=AdequacySection(none_reason="a fixture ticket touches no seam"),
    edge_cases=AdequacySection(none_reason="a fixture ticket has no edge cases"),
    test_strategy=AdequacySection(content="the test that builds this fixture"),
    acceptance_criteria=AdequacySection(none_reason="the fixture declares no acceptance criteria"),
)


def _started(number: int, *, state: str) -> Ticket:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR, state=state, overlay=_OVERLAY, issue_url=_ISSUE.format(number)
    )
    PlanArtifact.record(ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY)
    transition = TicketTransition.objects.create(ticket=ticket, from_state="scoped", to_state=state)
    TicketTransition.objects.filter(pk=transition.pk).update(created_at=timezone.now() - dt.timedelta(hours=48))
    return ticket


def _pending(ticket: Ticket, phase: str) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase)


class RetiredTaskClassificationTests(TestCase):
    def test_a_tested_ticket_whose_only_task_is_retired_is_busy_with_its_review(self) -> None:
        ticket = _started(7101, state=Ticket.State.TESTED)
        retire_irrelevant(_pending(ticket, "testing"), cause=_CAUSE)

        verdict = classify(ticket, Context.build())

        assert verdict is not None
        assert verdict.kind is Kind.BUSY
        assert "reviewing" in verdict.reason

    def test_the_same_task_failed_without_a_next_step_would_read_idle(self) -> None:
        ticket = _started(7102, state=Ticket.State.TESTED)
        _pending(ticket, "testing").fail(reason=f"{SUPERSEDED_PREFIX}{_CAUSE}", by_holder=False)

        verdict = classify(ticket, Context.build())

        assert verdict is not None
        assert verdict.kind is Kind.IDLE
        assert verdict.kind.unexplained

    def test_a_ticket_in_review_reads_as_waiting_on_its_pull_request(self) -> None:
        ticket = _started(7103, state=Ticket.State.PR_OPENED)
        retire_irrelevant(_pending(ticket, "testing"), cause=_CAUSE)

        verdict = classify(ticket, Context.build())

        assert verdict is not None
        assert verdict.kind is Kind.WAITING
        assert not verdict.kind.unexplained

    def test_a_live_reviewer_ticket_reads_as_waiting_on_the_recorded_reason(self) -> None:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            overlay=_OVERLAY,
            issue_url="https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/41",
        )
        stale = _pending(ticket, "reviewing")
        retire_irrelevant(stale, cause=_CAUSE)
        ticket.refresh_from_db()

        verdict = classify(ticket, Context.build())

        assert verdict is not None
        assert verdict.kind is Kind.WAITING
        assert f"task {stale.pk}" in verdict.reason
