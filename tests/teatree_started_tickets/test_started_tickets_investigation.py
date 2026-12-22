"""A halt is investigated once, and the admin is asked after the investigation, whatever it found."""

import datetime as dt
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError, NoPlanArtifactError
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.task_handoff import record_deferred_question
from teatree.core.models.ticket_scheduling import PLANNING_HANDOFF_KEY
from teatree.started_tickets import asks, investigation, ladder
from teatree.started_tickets.investigation import Outcome
from teatree.started_tickets.rounds import Rounds
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Anchor, Kind, Verdict
from tests.teatree_started_tickets.test_started_tickets import _ADEQUACY, _failed, _pending, _started
from tests.teatree_started_tickets.test_started_tickets_delivery import (
    _forge,
    _forge_recorded_the_merge,
    _merge_request,
)
from tests.teatree_started_tickets.test_started_tickets_interrupted import CRASHED, VENUE_LIMIT, _tested_with_work
from tests.teatree_started_tickets.test_started_tickets_plan_once import _halt, _planning_tasks

_NOT_DECIDED = "the debugging run could not tell what is wrong"
_ASKS_FOR_A_DECISION = {"needs_user_input": True, "user_input_reason": "Which of the two designs should the fix take?"}
_OWNER_STOP = {
    "needs_user_input": True,
    "user_input_reason": "May the factory buy the paid plan the fix needs?",
    "user_input_kind": "money_or_plan",
    "user_input_checked": ["The free plan was tried first."],
    "user_input_card": {
        "blocker": "Only the owner spends money.",
        "why": "The fix needs a paid plan.",
        "options": [
            {"label": "buy", "description": "buy the plan", "recommended": True},
            {"label": "skip", "description": "leave the ticket stopped"},
        ],
    },
}


def _cards(ticket: Ticket) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:"))


_AWAY = "the reviewer is away"


def _under_a_wait(ticket: Ticket) -> Ticket:
    ticket.record_wait(_AWAY, until=timezone.now() + dt.timedelta(days=1), set_by="tests")
    return Ticket.objects.get(pk=ticket.pk)


def _scheduled(number: int) -> tuple[Ticket, str, str]:
    ticket = _under_a_wait(_started(number, state=Ticket.State.CODED))
    return ticket, "testing", ladder.schedule(Verdict(ticket, Kind.IDLE, "idle", phase="testing"))


def _halted_in_review(number: int, *, planned: bool) -> tuple[Ticket, str, str]:
    ticket = _started(number, state=Ticket.State.REVIEW_REQUESTED) if planned else _started(number)
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_REQUESTED)
    _merge_request(ticket, number, PullRequest.State.OPEN)
    attempt = _failed(ticket, "e2e", hours_ago=0).attempts.get()
    ticket = _under_a_wait(ticket)
    with _forge():
        return ticket, "e2e", ladder.on_halt(Verdict(ticket, Kind.HALTED, "halted", phase="e2e", anchor_pk=attempt.pk))


def _halted_without_a_content_failure(number: int) -> tuple[Ticket, str, str]:
    ticket = _tested_with_work(number)
    errors = (CRASHED, VENUE_LIMIT, CRASHED, VENUE_LIMIT, CRASHED)
    *_, attempt = (_failed(ticket, "reviewing", error=error, hours_ago=0).attempts.get() for error in errors)
    ticket = _under_a_wait(ticket)
    verdict = Verdict(ticket, Kind.HALTED, "halted", phase="reviewing", anchor_pk=attempt.pk)
    return ticket, "reviewing", ladder.on_halt(verdict)


_LADDER_MINTS = {
    "schedule": _scheduled,
    "debugging": lambda number: _halted_in_review(number, planned=True),
    "planning": lambda number: _halted_in_review(number, planned=False),
    "re-run": _halted_without_a_content_failure,
}


def _budget(ticket: Ticket, state: str = Ticket.State.CODED, phase: str = "testing") -> None:
    _halt(ticket, state, phase)


def _investigation(ticket: Ticket) -> Task:
    [task] = ticket.tasks.filter(phase="debugging", status__in=Task.Status.active())
    return task


def _finish(task: Task, *, failed: bool = False, result: dict | list | None = None) -> TaskAttempt:
    attempt = TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1 if failed else 0,
        error=_NOT_DECIDED if failed else "",
        result=result or {},
    )
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED if failed else Task.Status.COMPLETED)
    return attempt


def _plan_through_the_hand_off(ticket: Ticket) -> Task:
    """Finish the planning task the way core does, so its hand-off mints the debugging task the ticket was owed."""
    [planning] = _pending(ticket)
    PlanArtifact.record(ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY)
    _finish(planning)
    ticket.plan(parent_task=planning)
    ticket.save()
    return _investigation(ticket)


class TestStartedTicketsInvestigation:
    @pytest.mark.django_db
    def test_a_ticket_with_no_plan_is_investigated_through_planning(self) -> None:
        ticket = _started(7401, state=Ticket.State.WORK_STARTED)

        _budget(ticket, Ticket.State.WORK_STARTED, "planning")

        [planning] = _pending(ticket)
        assert planning.phase == "planning"
        assert ticket.extra[PLANNING_HANDOFF_KEY]["phase"] == "debugging"
        assert ticket.extra[investigation.INVESTIGATION_KEY]["task"] == planning.pk
        assert Anchor.read(ticket) is None
        assert _cards(ticket) == []

    @pytest.mark.django_db
    def test_a_finished_debugging_task_of_a_ticket_that_was_planned_first_is_followed_by_the_admins_card(self) -> None:
        ticket = _started(7426, state=Ticket.State.WORK_STARTED)
        _budget(ticket, Ticket.State.WORK_STARTED, "planning")
        debugging = _plan_through_the_hand_off(ticket)
        assert debugging.parent_task.phase == "planning"
        _finish(debugging)

        [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        assert outcome.action.startswith("asked the owner")
        assert ticket.tasks.filter(phase="coding").count() == 0

    @pytest.mark.django_db
    def test_a_failed_debugging_task_of_a_ticket_that_was_planned_first_is_not_left_to_the_idle_grace(self) -> None:
        ticket = _started(7427, state=Ticket.State.WORK_STARTED)
        _budget(ticket, Ticket.State.WORK_STARTED, "planning")
        attempt = _finish(_plan_through_the_hand_off(ticket), failed=True)
        undecided = investigation.finished(ticket, Anchor.read(ticket))

        [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        assert (outcome.kind, _NOT_DECIDED in outcome.reason, undecided) == ("halted", True, attempt)

    @pytest.mark.django_db
    def test_worked_on_code_with_no_plan_artifact_is_asked_about_and_never_sent_back_to_planning(self) -> None:
        ticket = _started(7402, state=Ticket.State.CODED)

        with patch.object(Ticket, "schedule_implementing", side_effect=NoPlanArtifactError("no plan recorded")):
            _budget(ticket)

        ticket.refresh_from_db()
        [card] = _cards(ticket)
        assert card.is_pending
        assert (ticket.state, _pending(ticket), _planning_tasks(ticket)) == (Ticket.State.CODED, [], 0)

    @pytest.mark.django_db
    @pytest.mark.parametrize("state", [Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED])
    def test_a_shipped_ticket_with_no_plan_is_asked_about_and_never_sent_back_to_planning(self, state: str) -> None:
        ticket = _started(7428)
        Ticket.objects.filter(pk=ticket.pk).update(state=state)
        ticket.refresh_from_db()
        _merge_request(ticket, 7428, PullRequest.State.OPEN)
        attempt = _failed(ticket, "e2e", hours_ago=0).attempts.get()

        with _forge():
            action = ladder.on_halt(Verdict(ticket, Kind.HALTED, "halted", phase="e2e", anchor_pk=attempt.pk))

        ticket.refresh_from_db()
        [card] = _cards(ticket)
        assert card.is_pending, action
        assert f"No planning task: the ticket is {state}, past the planning phase." in card.evidence["failure"]
        assert (ticket.state, _pending(ticket), _planning_tasks(ticket)) == (state, [], 0)

    @pytest.mark.django_db
    @pytest.mark.parametrize(("mint", "number"), [(mint, 7430 + index) for index, mint in enumerate(_LADDER_MINTS)])
    def test_a_mint_a_recorded_wait_refuses_is_tried_after_it_with_nothing_asked_or_spent(
        self, mint: str, number: int
    ) -> None:
        ticket, phase, action = _LADDER_MINTS[mint](number)

        assert action.startswith("none:"), action
        assert _AWAY in action
        assert (_cards(ticket), _pending(ticket), Rounds.of(ticket, phase).rerun_spent()) == ([], [], False)

    @pytest.mark.django_db
    def test_an_investigation_the_ticket_refuses_is_asked_about(self) -> None:
        ticket = _started(7403, state=Ticket.State.CODED)

        with patch.object(Ticket, "schedule_implementing", side_effect=InvalidTransitionError("frozen")) as schedule:
            _budget(ticket)

        [card] = _cards(ticket)
        assert schedule.called
        assert card.is_pending
        assert _pending(ticket) == []

    @pytest.mark.django_db
    def test_work_the_forge_says_is_done_is_settled_and_never_investigated(self) -> None:
        ticket = _started(7404, state=Ticket.State.CODED)
        _merge_request(ticket, 7404, PullRequest.State.MERGED)
        _forge_recorded_the_merge(ticket, 7404)

        with _forge():
            _budget(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert (_pending(ticket), _cards(ticket)) == ([], [])

    @pytest.mark.django_db
    def test_a_halt_after_the_investigation_is_asked_and_never_investigated_twice(self) -> None:
        ticket = _started(7405, state=Ticket.State.CODED)
        _budget(ticket)
        _finish(_investigation(ticket))

        _halt(ticket, Ticket.State.CODED, "testing")

        [card] = _cards(ticket)
        assert card.is_pending
        assert ticket.tasks.filter(phase="debugging").count() == 1
        assert _pending(ticket) == []

    @pytest.mark.django_db
    def test_the_dry_run_says_it_would_investigate_and_writes_nothing(self) -> None:
        ticket = _started(7407, state=Ticket.State.CODED)
        _failed(ticket, "testing", hours_ago=0)
        _failed(ticket, "testing", hours_ago=0)

        [outcome] = [o for o in sweep(dry_run=True) if o.ticket == ticket.pk]

        assert outcome.action.startswith("would investigate")
        assert (_pending(ticket), _cards(ticket)) == ([], [])

    @pytest.mark.django_db
    def test_a_finished_investigation_is_followed_by_the_admins_card_and_never_by_the_halted_step(self) -> None:
        ticket = _started(7410, state=Ticket.State.CODED)
        _budget(ticket)
        _finish(_investigation(ticket), result={"summary": "The fixture path was wrong; it is fixed on the branch."})

        [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        [card] = _cards(ticket)
        assert outcome.action.startswith("asked the owner")
        assert "ran a debugging task on testing after it stopped" in card.evidence["quoted"]
        assert "The fixture path was wrong; it is fixed on the branch." in card.evidence["quoted"]
        assert "debugging task report" in card.evidence["quoted"]
        assert (_pending(ticket), _planning_tasks(ticket), PlanArtifact.objects.filter(ticket=ticket).count()) == (
            [],
            0,
            1,
        )

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("failed", "result", "expected"),
        [
            pytest.param(False, {}, Outcome.FIXED, id="succeeded"),
            pytest.param(True, {}, Outcome.UNDECIDED, id="failed"),
            pytest.param(False, {"needs_user_input": True}, Outcome.UNDECIDED, id="stopped-for-a-decision"),
            pytest.param(False, ["not", "an", "object"], Outcome.FIXED, id="a-result-that-is-no-object"),
        ],
    )
    def test_an_investigation_is_read_from_how_its_task_ended(
        self, *, failed: bool, result: dict | list, expected: Outcome
    ) -> None:
        ticket = _started(7411, state=Ticket.State.CODED)
        _budget(ticket)
        _finish(_investigation(ticket), failed=failed, result=result)

        assert investigation.outcome(ticket, Anchor.read(ticket)) is expected

    @pytest.mark.django_db
    def test_an_investigation_has_no_outcome_while_it_runs_or_once_an_admin_answered_after_it(self) -> None:
        ticket = _started(7412, state=Ticket.State.CODED)
        _budget(ticket)
        running = investigation.outcome(ticket, Anchor.read(ticket))
        _finish(_investigation(ticket))
        finished = investigation.outcome(ticket, Anchor.read(ticket))
        Anchor.write(ticket, phase="testing", via="answer:resume")

        assert (running, finished) == (None, Outcome.FIXED)
        assert investigation.outcome(ticket, Anchor.read(ticket)) is None
        assert investigation.owed(ticket, Anchor.read(ticket))

    @pytest.mark.django_db
    def test_a_failed_investigation_raises_exactly_one_card_anchored_on_its_attempt(self) -> None:
        ticket = _started(7420, state=Ticket.State.CODED)
        _budget(ticket)
        attempt = _finish(_investigation(ticket), failed=True)

        sweep()
        sweep()

        [card] = _cards(ticket)
        assert card.dedupe_marker == f"{asks.ASK_PREFIX}{ticket.pk}:halt:{attempt.pk}"
        assert "ran a debugging task on testing, and it could not decide what to do" in card.evidence["quoted"]
        assert _NOT_DECIDED in card.evidence["quoted"]
        assert _pending(ticket) == []

    @pytest.mark.django_db
    def test_an_investigation_that_asks_for_a_decision_raises_one_card_carrying_its_question(self) -> None:
        ticket = _started(7421, state=Ticket.State.CODED)
        _budget(ticket)
        attempt = _finish(_investigation(ticket), result=_ASKS_FOR_A_DECISION)

        sweep()

        [card] = _cards(ticket)
        assert card.dedupe_marker == f"{asks.ASK_PREFIX}{ticket.pk}:halt:{attempt.pk}"
        assert "Which of the two designs" in card.evidence["quoted"]
        assert _pending(ticket) == []

    @pytest.mark.django_db
    def test_an_investigation_that_stops_for_an_owner_decision_leaves_the_one_card_to_core(self) -> None:
        ticket = _started(7422, state=Ticket.State.CODED)
        _budget(ticket)
        task = _investigation(ticket)
        _finish(task, result=_OWNER_STOP)
        core_card = record_deferred_question(task)

        [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        assert (outcome.kind, f"owner question #{core_card.pk}" in outcome.reason) == ("waiting", True)
        assert core_card.is_pending
        assert _cards(ticket) == []

    @pytest.mark.django_db
    def test_a_successful_investigation_raises_one_card_anchored_on_the_halted_attempt(self) -> None:
        ticket = _started(7423, state=Ticket.State.CODED)
        _budget(ticket)
        _finish(_investigation(ticket))

        sweep()
        sweep()

        [card] = _cards(ticket)
        last = TaskAttempt.objects.filter(task__ticket=ticket, task__phase="testing").latest("pk")
        assert card.dedupe_marker == f"{asks.ASK_PREFIX}{ticket.pk}:halt:{last.pk}"
        assert "ran a debugging task on testing after it stopped" in card.evidence["quoted"]
        assert ticket.tasks.filter(phase="debugging").count() == 1
        assert _pending(ticket) == []

    @pytest.mark.django_db
    def test_a_dismissed_card_of_a_failed_investigation_keeps_the_ticket_stopped_without_a_second_card(self) -> None:
        ticket = _started(7424, state=Ticket.State.CODED)
        _budget(ticket)
        _finish(_investigation(ticket), failed=True)
        sweep()
        [card] = _cards(ticket)
        DeferredQuestion.consume(card.pk, dismissed_reason="the owner dismissed it")

        [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        assert not outcome.action.startswith("asked the owner")
        assert _pending(ticket) == []
        assert _cards(ticket) == [card]

    @pytest.mark.django_db
    def test_an_investigation_the_owner_chose_is_not_followed_by_a_chain_of_debugging_tasks(self) -> None:
        ticket = _started(7425, state=Ticket.State.CODED)
        _budget(ticket)
        _finish(_investigation(ticket), failed=True)
        sweep()
        [card] = _cards(ticket)
        assert card.apply_answer("investigate", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        sweep()
        _finish(_investigation(ticket), failed=True)

        sweep()
        sweep()

        assert ticket.tasks.filter(phase="debugging").count() == 2
        assert (_cards(ticket), _pending(ticket)) == ([card], [])
