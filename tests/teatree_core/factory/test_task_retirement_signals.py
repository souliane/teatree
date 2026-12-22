"""A terminal ticket transition retires, in its own transaction, every open task the new state no longer calls for."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase

from teatree.backends.gitlab.sync_terminal import apply_merged_status
from teatree.core.factory.task_relevance import irrelevance_reason
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX, FailureKind
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.types import SyncResult
from tests.teatree_core.conftest import record_confirmed_merge_for_test

_State = Ticket.State
_PR_URL = "https://gitlab.com/org/repo/-/merge_requests/7"
#: The delivery gates guard evidence this file does not build; the transition's own wiring is what is tested.
_GATE_LOOKUP = "teatree.core.models.ticket.get_gate"


def _ticket(state: str = _State.REVIEW_REQUESTED) -> Ticket:
    return Ticket.objects.create(overlay="test", state=state)


def _insert(ticket: Ticket, phase: str, *, status: str = Task.Status.PENDING) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)


def _open(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(status__in=Task.Status.active()).order_by("pk"))


def _assert_retired_by(task: Task, transition: str) -> None:
    task.refresh_from_db()
    assert task.status == Task.Status.FAILED
    assert task.failure_kind == FailureKind.SUPERSEDED
    assert task.failure_reason.startswith(SUPERSEDED_PREFIX)
    assert transition in task.failure_reason


def _merge_then_fail(ticket: Ticket) -> None:
    with transaction.atomic():
        ticket.reconcile_merged()
        ticket.save()
        msg = "a later write failed"
        raise RuntimeError(msg)


def _passing_gate(_ticket: Ticket) -> None:
    return None


class RetireAtTheTransitionTests(TransactionTestCase):
    def test_booking_yields_while_sync_holds_the_ticket_for_retirement(self) -> None:
        ticket = _ticket(_State.CODED)
        testing = _insert(ticket, "testing")

        def check_admission() -> None:
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '2s'")
                    assert not Task.objects.record_admission(testing.pk, cheap_class=None)
                    with pytest.raises(InvalidTransitionError, match="Task or ticket is being updated"):
                        testing.claim(claimed_by="worker")
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            Ticket.objects.select_for_update().get(pk=ticket.pk)
            pool.submit(check_admission).result(timeout=10)
            assert ticket.merge_extra(also_set={"state": _State.MERGED})

        testing.refresh_from_db()
        assert testing.admitted_at is None
        _assert_retired_by(testing, "sync landing")

    def test_the_merge_of_a_tickets_only_merge_request_drops_its_queued_fix_round_and_refuses_the_next(self) -> None:
        ticket = _ticket()
        record_confirmed_merge_for_test(ticket)
        queued_fix = _insert(ticket, "debugging")

        with transaction.atomic():
            ticket.reconcile_merged()
            ticket.save()

        _assert_retired_by(queued_fix, "reconcile_merged")
        assert irrelevance_reason(_insert(ticket, "debugging")) is not None

    def test_a_merge_retires_the_pending_testing_and_coding_tasks_on_commit(self) -> None:
        ticket = _ticket()
        record_confirmed_merge_for_test(ticket)
        testing, coding = _insert(ticket, "testing"), _insert(ticket, "coding")

        with transaction.atomic():
            ticket.reconcile_merged()
            ticket.save()

        assert _open(ticket) == []
        _assert_retired_by(testing, "reconcile_merged")
        _assert_retired_by(coding, "reconcile_merged")

    def test_a_failing_write_after_the_save_rolls_the_retirement_back(self) -> None:
        ticket = _ticket()
        record_confirmed_merge_for_test(ticket)
        testing = _insert(ticket, "testing")

        with pytest.raises(RuntimeError, match="a later write failed"):
            _merge_then_fail(ticket)

        testing.refresh_from_db()
        assert testing.status == Task.Status.PENDING


class RetireAtEveryTerminalTransitionTests(TestCase):
    def test_ignore_retires_the_pending_lifecycle_tasks(self) -> None:
        ticket = _ticket(_State.CODED)
        testing = _insert(ticket, "testing")

        ticket.ignore()
        ticket.save()

        _assert_retired_by(testing, "ignore")

    def test_mark_merged_retires_the_pending_testing_task(self) -> None:
        ticket = _ticket()
        record_confirmed_merge_for_test(ticket)
        testing = _insert(ticket, "testing")

        ticket.mark_merged()
        ticket.save()

        _assert_retired_by(testing, "mark_merged")

    def test_mark_delivered_retires_a_pending_coding_task(self) -> None:
        ticket = _ticket(_State.RETRO_RECORDED)
        coding = _insert(ticket, "coding")

        with patch(_GATE_LOOKUP, return_value=_passing_gate):
            ticket.mark_delivered()
        ticket.save()

        _assert_retired_by(coding, "mark_delivered")

    def test_a_claimed_task_is_left_to_its_run(self) -> None:
        ticket = _ticket(_State.CODED)
        claimed = _insert(ticket, "testing", status=Task.Status.CLAIMED)

        ticket.ignore()
        ticket.save()

        claimed.refresh_from_db()
        assert claimed.status == Task.Status.CLAIMED

    def test_a_phase_the_rule_does_not_know_survives_every_terminal_transition(self) -> None:
        ticket = _ticket()
        record_confirmed_merge_for_test(ticket)
        unknown = _insert(ticket, "escalation_composing")

        ticket.reconcile_merged()
        ticket.save()
        ticket.retrospect()
        ticket.save()
        with patch(_GATE_LOOKUP, return_value=_passing_gate):
            ticket.mark_delivered()
        ticket.save()

        unknown.refresh_from_db()
        assert unknown.status == Task.Status.PENDING

    def test_a_save_that_does_not_write_the_state_keeps_the_retirement_for_the_one_that_does(self) -> None:
        ticket = _ticket(_State.CODED)
        testing = _insert(ticket, "testing")

        ticket.ignore()
        ticket.save(update_fields=["extra"])
        testing.refresh_from_db()
        assert testing.status == Task.Status.PENDING

        ticket.save(update_fields=["state"])
        _assert_retired_by(testing, "ignore")


class RetireOnTheSyncLandingTests(TestCase):
    def test_a_sync_that_lands_the_merge_retires_the_pending_testing_task(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test", state=_State.REVIEW_REQUESTED, extra={"prs": {_PR_URL: {"state": "opened"}}}
        )
        testing = _insert(ticket, "testing")

        apply_merged_status(ticket, {_PR_URL}, SyncResult())

        ticket.refresh_from_db()
        assert ticket.state == _State.MERGED
        _assert_retired_by(testing, "sync")

    def test_a_bulk_write_that_keeps_the_state_retires_nothing(self) -> None:
        ticket = _ticket(_State.MERGED)
        testing = _insert(ticket, "testing")

        ticket.merge_extra(set_keys={"note": "x"}, also_set={"state": _State.MERGED})

        testing.refresh_from_db()
        assert testing.status == Task.Status.PENDING
