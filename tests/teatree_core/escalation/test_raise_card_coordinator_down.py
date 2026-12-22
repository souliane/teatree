"""The fence when no coordinator runs at the call, and the one table of how a fenced card can end."""

import datetime as dt
from collections.abc import Callable

from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.escalation import (
    COORDINATOR_RESTART_WAIT,
    ESCALATION_DEADLINE,
    close_answered_request,
    settle_expired_escalations,
)
from teatree.core.escalation.raise_card import hold_task_card, raise_card
from teatree.core.modelkit.owner_action import MARKER_PREFIX as ACTION_MARKER_PREFIX
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, EscalationRequest, Task, Ticket
from tests.factories import SessionFactory, TaskFactory, TicketFactory
from tests.teatree_core.escalation.test_raise_card import (
    _QUESTION,
    _held,
    _original_card,
    _requests,
    _running_task,
    _standing_coordinator,
    _task_facts,
)

_SECOND = dt.timedelta(seconds=1)
_DOWN = "the coordinator was down"
_SILENT = "did not answer"


def _age(row: DeferredQuestion, age: dt.timedelta) -> None:
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=timezone.now() - age)


def _start(coordinator: Task) -> None:
    Task.objects.filter(pk=coordinator.pk).update(
        status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + dt.timedelta(minutes=5)
    )


def _stop(coordinator: Task) -> None:
    Task.objects.filter(pk=coordinator.pk).update(status=Task.Status.FAILED, lease_expires_at=None)


def _first_checked_fact() -> str:
    return EscalationRequest.objects.get().facts["checked"][0]


class ACoordinatorThatIsDownAtTheCallLeavesTheOriginalCardAfterTheRestartWait(TestCase):
    def setUp(self) -> None:
        self.task = _running_task(TicketFactory())
        self.facts = _task_facts(self.task)
        self.coordinator = _standing_coordinator()

    def _ask(self) -> DeferredQuestion:
        raise_card(self.facts, decision=AdminDecision.ARCHITECTURE)
        (request,) = _requests()
        return request

    def test_the_restart_wait_is_one_minute(self) -> None:
        assert dt.timedelta(seconds=60) == COORDINATOR_RESTART_WAIT

    def test_inside_the_restart_wait_nothing_is_raised(self) -> None:
        _age(self._ask(), COORDINATOR_RESTART_WAIT - 5 * _SECOND)

        assert settle_expired_escalations() == 0
        assert EscalationRequest.objects.count() == 0

    def test_after_the_restart_wait_the_original_card_is_raised_and_says_the_coordinator_was_down(self) -> None:
        _age(self._ask(), COORDINATOR_RESTART_WAIT + _SECOND)

        assert settle_expired_escalations() == 1

        raised = EscalationRequest.objects.get()
        assert _DOWN in raised.facts["checked"][0].lower()
        assert raised.facts["checked"][1:] == list(self.facts.checked)
        assert (raised.dedupe_marker, raised.facts["subject"], raised.facts["blocker"]) == (
            self.facts.dedupe_marker,
            self.facts.subject,
            self.facts.blocker,
        )
        assert _requests() == []

    def test_a_coordinator_that_restarted_inside_the_wait_keeps_the_full_deadline(self) -> None:
        request = self._ask()
        _start(self.coordinator)
        _age(request, COORDINATOR_RESTART_WAIT + _SECOND)

        assert settle_expired_escalations() == 0

        _age(request, ESCALATION_DEADLINE + _SECOND)
        assert settle_expired_escalations() == 1
        assert _SILENT in _first_checked_fact()

    def test_a_coordinator_that_ran_at_the_call_keeps_the_full_deadline_even_if_it_stops(self) -> None:
        _start(self.coordinator)
        request = self._ask()
        _stop(self.coordinator)
        _age(request, COORDINATOR_RESTART_WAIT + _SECOND)

        assert settle_expired_escalations() == 0

        _age(request, ESCALATION_DEADLINE + _SECOND)
        assert settle_expired_escalations() == 1
        assert _SILENT in _first_checked_fact()

    def test_a_lease_that_lapsed_is_not_a_running_coordinator(self) -> None:
        Task.objects.filter(pk=self.coordinator.pk).update(
            status=Task.Status.CLAIMED, lease_expires_at=timezone.now() - _SECOND
        )
        _age(self._ask(), COORDINATOR_RESTART_WAIT + _SECOND)

        assert settle_expired_escalations() == 1
        assert _DOWN in _first_checked_fact().lower()

    def test_the_asking_task_does_not_count_as_its_own_coordinator(self) -> None:
        ticket = TicketFactory()
        asker = TaskFactory.create(
            ticket=ticket,
            session=SessionFactory.create(ticket=ticket, agent_id="coordinating"),
            phase="coordinating",
            status=Task.Status.CLAIMED,
            lease_expires_at=timezone.now() + dt.timedelta(minutes=5),
        )
        raise_card(_task_facts(asker, marker="task-need:own"), decision=AdminDecision.ARCHITECTURE)
        (request,) = _requests()
        _age(request, COORDINATOR_RESTART_WAIT + _SECOND)

        assert settle_expired_escalations() == 1

    def test_a_card_the_task_wrote_keeps_its_question_and_says_the_coordinator_was_down(self) -> None:
        task = _running_task(TicketFactory(short_description="Order of the backfill and the migration"))
        _held(task)
        (request,) = _requests()
        _age(request, COORDINATOR_RESTART_WAIT + _SECOND)

        assert settle_expired_escalations() == 1

        row = DeferredQuestion.owner_pending().get()
        card = QuestionCard.from_row(row.evidence, row.options_json)
        assert card is not None
        assert _DOWN in card.checked[0].lower()
        assert row.parked_task_id == task.pk


def _ending(task: Task, request: DeferredQuestion) -> str:
    request.refresh_from_db()
    task.refresh_from_db()
    if request.is_pending:
        return "still waiting"
    if EscalationRequest.objects.exists() or DeferredQuestion.owner_pending().exists():
        return "card"
    if task.status == Task.Status.FAILED:
        return "failed task"
    if request.audits.filter(resolver_id="coordinator_reply").exists():
        return "answered"
    return "silent"


def _nothing(_task: Task, _request: DeferredQuestion) -> None:
    return None


def _answered(_task: Task, request: DeferredQuestion) -> None:
    close_answered_request(request)


def _asker_ends(status: str) -> Callable[[Task, DeferredQuestion], None]:
    def end(task: Task, _request: DeferredQuestion) -> None:
        Task.objects.filter(pk=task.pk).update(status=status)

    return end


def _facts_card(ticket_title: str) -> Callable[[], Task]:
    def ask() -> Task:
        task = _running_task(TicketFactory(short_description=ticket_title))
        raise_card(_task_facts(task), decision=AdminDecision.ARCHITECTURE)
        return task

    return ask


def _task_card(ticket_title: str) -> Callable[[], Task]:
    def ask() -> Task:
        task = _running_task(TicketFactory(short_description=ticket_title))
        _held(task)
        return task

    return ask


def _unrecordable_task_card() -> Task:
    """A held card whose marker the question store keeps for action cards, so it can never be recorded."""
    task = _running_task(TicketFactory(short_description=_TITLE))
    hold_task_card(task, _QUESTION, _original_card(), dedupe_marker=f"{ACTION_MARKER_PREFIX}merge:held")
    return task


def _forget_everything() -> None:
    for model in (DeferredQuestion, EscalationRequest, Ticket):
        model.objects.all().delete()


_TITLE = "Order of the backfill and the migration"
_ENDINGS: tuple[tuple[str, bool, Callable[[Task, DeferredQuestion], None], dt.timedelta, str], ...] = (
    ("answered", True, _answered, ESCALATION_DEADLINE, "answered"),
    ("unanswered", True, _nothing, ESCALATION_DEADLINE, "card"),
    ("down", False, _nothing, COORDINATOR_RESTART_WAIT, "card"),
    ("asking task finished", True, _asker_ends(Task.Status.COMPLETED), ESCALATION_DEADLINE, "card"),
    ("asking task failed", True, _asker_ends(Task.Status.FAILED), ESCALATION_DEADLINE, "card"),
    ("asking task finished, down", False, _asker_ends(Task.Status.COMPLETED), COORDINATOR_RESTART_WAIT, "card"),
    ("asking task failed, down", False, _asker_ends(Task.Status.FAILED), COORDINATOR_RESTART_WAIT, "card"),
)


class AFencedCardNeverEndsSilent(TestCase):
    """Every way a held card can end is an answer, a card or a failed task."""

    def _run(self, ask: Callable[[], Task], *, live: bool, then: Callable, wait: dt.timedelta) -> str:
        coordinator = _standing_coordinator()
        if live:
            _start(coordinator)
        task = ask()
        (request,) = _requests()
        then(task, request)
        _age(request, wait + _SECOND)
        settle_expired_escalations()
        assert settle_expired_escalations() == 0
        return _ending(task, request)

    def test_each_state_ends_with_an_answer_a_card_or_a_failed_task(self) -> None:
        shapes = (("situation facts", _facts_card(_TITLE)), ("task card", _task_card(_TITLE)))
        for shape, ask in shapes:
            for state, live, then, wait, expected in _ENDINGS:
                with self.subTest(shape=shape, state=state):
                    ending = self._run(ask, live=live, then=then, wait=wait)

                    assert ending == expected
                    assert ending in {"answered", "card", "failed task"}
                _forget_everything()

    def test_a_task_card_that_cannot_reach_the_admin_fails_the_asking_task(self) -> None:
        for state, live, wait in (("unanswered", True, ESCALATION_DEADLINE), ("down", False, COORDINATOR_RESTART_WAIT)):
            with self.subTest(state=state):
                assert self._run(_unrecordable_task_card, live=live, then=_nothing, wait=wait) == "failed task"
            _forget_everything()
