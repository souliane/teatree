"""A ticket is planned once: a failure after planning is investigated and asked, never planned again by itself."""

import datetime as dt
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.gates import plan_currency_gate
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric import Rubric
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.started_tickets import asks, investigation, ladder
from teatree.started_tickets.recovery import RECOVERY_KEY
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Anchor
from tests.teatree_started_tickets.test_started_tickets import (
    _DEFECT,
    _fail_the_investigation,
    _failed,
    _outcome_of,
    _owner_questions,
    _pending,
    _started,
)

_AFTER_PLANNING = (
    pytest.param(Ticket.State.CODED, "testing", id="testing"),
    pytest.param(Ticket.State.TESTED, "reviewing", id="reviewing"),
    pytest.param(Ticket.State.SELF_REVIEWED, "shipping", id="shipping"),
)
_NUMBER = {"testing": 1, "reviewing": 2, "shipping": 3}
_SEAM_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="the fixture ticket's plan"),
    integration_seams=AdequacySection(content=["src/seam.py"]),
    edge_cases=AdequacySection(none_reason="a fixture ticket has no edge cases"),
    test_strategy=AdequacySection(content="the test that builds this fixture"),
    acceptance_criteria=AdequacySection(content=["a retried planning task mints exactly one planning task"]),
)
_MOVED = "d" * 40


def _checked_out(number: int, state: str, tmp_path: Path) -> Ticket:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=state,
        overlay="t3-teatree",
        issue_url=f"https://gitlab.com/example-group/tooling/example-factory/-/work_items/{number}",
    )
    PlanArtifact.record(
        ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_SEAM_ADEQUACY
    )
    Worktree.objects.create(
        ticket=ticket, repo_path=str(tmp_path), branch="work", extra={"worktree_path": str(tmp_path)}
    )
    return ticket


def _halt(ticket: Ticket, state: str, phase: str) -> None:
    ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
    Ticket.objects.filter(pk=ticket.pk).update(state=state)
    _failed(ticket, phase, hours_ago=0)
    _failed(ticket, phase, hours_ago=0)
    sweep()
    ticket.refresh_from_db()


def _plan_and_rubric(ticket: Ticket) -> tuple[int, list[tuple[int, str]]]:
    rows = [
        row for rubric in Rubric.objects.filter(ticket=ticket) for row in rubric.criteria.values_list("ordinal", "text")
    ]
    return PlanArtifact.objects.filter(ticket=ticket).count(), rows


def _planning_tasks(ticket: Ticket) -> int:
    return ticket.tasks.filter(phase="planning").count()


class TestStartedTicketsPlanOnce:
    @pytest.mark.django_db
    @pytest.mark.parametrize(("state", "phase"), _AFTER_PLANNING)
    def test_a_phase_that_spends_its_repair_budget_is_investigated_without_a_card_and_the_plan_count_stays_one(
        self, state: str, phase: str
    ) -> None:
        ticket = _started(7000 + _NUMBER[phase], state=state)
        plan = PlanArtifact.objects.filter(ticket=ticket).values().get()

        _halt(ticket, state, phase)

        [debugging] = _pending(ticket)
        assert debugging.phase == "debugging"
        assert _DEFECT in debugging.execution_reason
        assert ticket.extra[investigation.INVESTIGATION_KEY]["task"] == debugging.pk
        assert Anchor.read(ticket) is None
        assert (ticket.state, _planning_tasks(ticket)) == (state, 0)
        assert PlanArtifact.objects.filter(ticket=ticket).values().get() == plan
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=asks.ASK_PREFIX).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize(("state", "phase"), _AFTER_PLANNING)
    def test_a_failure_after_planning_keeps_the_ticket_where_it_is_and_never_codes_or_plans_again(
        self, state: str, phase: str
    ) -> None:
        ticket = _started(7100 + _NUMBER[phase], state=state)

        _halt(ticket, state, phase)

        assert ticket.state == state
        assert ticket.tasks.filter(phase="coding").count() == 0
        assert _planning_tasks(ticket) == 0
        assert PlanArtifact.objects.filter(ticket=ticket).count() == 1

    @pytest.mark.django_db
    def test_a_coding_halt_is_investigated_and_does_not_plan(self) -> None:
        ticket = _started(7200, state=Ticket.State.PLAN_RECORDED)

        _halt(ticket, Ticket.State.PLAN_RECORDED, "coding")

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert _planning_tasks(ticket) == 0

    @pytest.mark.django_db
    def test_a_halt_never_reads_the_remote_or_plans_again_when_the_base_moved(self, tmp_path: Path) -> None:
        ticket = _checked_out(7310, Ticket.State.CODED, tmp_path)

        with patch.object(plan_currency_gate, "fetch_target_head", side_effect=AssertionError("fetched")):
            _halt(ticket, Ticket.State.CODED, "testing")

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert ticket.state == Ticket.State.CODED

    @pytest.mark.django_db
    def test_the_dry_run_names_the_phase_without_reading_the_remote(self, tmp_path: Path) -> None:
        ticket = _checked_out(7320, Ticket.State.CODED, tmp_path)
        _failed(ticket, "testing", hours_ago=0)
        _failed(ticket, "testing", hours_ago=0)

        with patch.object(plan_currency_gate, "fetch_target_head", side_effect=AssertionError("fetched")):
            [outcome] = sweep(dry_run=True)

        assert outcome.action == "would investigate: a debugging task on the failure, then ask the admin"


class TestTheOwnersAnswerStillDecidesAReplan(TestCase):
    def _card(self, number: int) -> DeferredQuestion:
        ticket = _started(number, state=Ticket.State.CODED)
        _halt(ticket, Ticket.State.CODED, "testing")
        _fail_the_investigation(ticket)
        sweep()
        [question] = _owner_questions()
        return question

    def test_an_explicit_rework_answer_replans_with_the_reply_as_input(self) -> None:
        question = self._card(7400)
        question.apply_answer("rework: split the migration", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        sweep()

        ticket = Ticket.objects.get(issue_url__endswith="/7400")
        [planning] = _pending(ticket)
        assert (planning.phase, ticket.state) == ("planning", Ticket.State.WORK_STARTED)
        assert "split the migration" in planning.execution_reason

    def test_an_answer_on_a_ticket_whose_checkout_git_cannot_read_is_applied(self) -> None:
        question = self._card(7410)
        ticket = Ticket.objects.get(issue_url__endswith="/7410")
        not_a_checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        Worktree.objects.create(
            ticket=ticket, repo_path=str(not_a_checkout), branch="work", extra={"worktree_path": str(not_a_checkout)}
        )
        question.apply_answer("rework: split the migration", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        sweep()

        question.refresh_from_db()
        assert question.applied_at is not None
        assert [task.phase for task in _pending(ticket)] == ["planning"]


class TestAReplyThatNamesNoOptionPlansNothing(TestCase):
    def test_free_text_on_a_core_halt_goes_to_the_coordinator_and_plans_nothing(self) -> None:
        ticket = _started(7500)
        question = DeferredQuestion.record(
            "Stuck ticket — investigate, rework, or ignore?", dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}"
        )
        DeferredQuestion.objects.filter(pk=question.pk).update(slack_channel="D0OWNER", slack_ts="1794423000.000100")
        question.refresh_from_db()
        assert question.apply_answer("why did it stop?", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        sweep()

        question.refresh_from_db()
        assert question.applied_at is not None
        assert Task.objects.get(pk=question.evidence["started_ticket_reply_to_coordinator"]).phase == "coordinating"
        assert _planning_tasks(ticket) == 0

    def test_applying_free_text_directly_plans_nothing(self) -> None:
        ticket = _started(7501)
        question = asks.record_ask(
            ticket, asks.AskKind.HALT, anchor_pk=0, problem=_DEFECT, now=ticket.transitions.latest("pk").created_at
        )

        action = ladder.apply_answer(ticket, "why did it stop?", phase="planning", source=question)

        assert action.startswith("none:")
        assert _pending(ticket) == []


class TestAFailedPlanningTaskIsRetriedWithoutAddingAPlan(TestCase):
    def test_the_retry_mints_one_planning_task_and_leaves_the_plan_and_rubric_alone(self) -> None:
        ticket = _started(7600)
        PlanArtifact.record(
            ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_SEAM_ADEQUACY
        )
        before = _plan_and_rubric(ticket)
        assert before[1]
        _failed(ticket, "planning", error="provision_failed: no space left on device", hours_ago=0)
        _outcome_of(ticket)
        ticket.refresh_from_db()
        after = dt.datetime.fromisoformat(ticket.extra[RECOVERY_KEY]["provisioning"]["after"])

        with patch("django.utils.timezone.now", return_value=after + dt.timedelta(seconds=1)):
            outcome = _outcome_of(ticket)

        assert outcome.action.startswith("retrying planning")
        assert [task.phase for task in _pending(ticket)] == ["planning"]
        assert _plan_and_rubric(ticket) == before
        assert before[0] == 1
