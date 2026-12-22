"""A pending owner card never holds a plain push of finished work; a recorded wait and a park in its cooldown do."""

import datetime as dt
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.cleanup_proof import live_remote
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.started_tickets import asks, parks, push_job, recovery
from teatree.started_tickets import stranded as stranded_module
from teatree.ticket_intake.factory_instance import PARK_LABEL
from tests._stranded_fixtures import (
    BRANCH,
    Slot,
    git,
    push_jobs,
    record_checkout,
    run_worker,
    stand_no_worker_up,
    stopped_for_input,
    stranded,
)
from tests.teatree_started_tickets.test_started_tickets import _ago, _outcome_of, _owner_questions


def _let_the_remote_cooldown_pass(ticket: Ticket) -> None:
    ticket.refresh_from_db()
    state = recovery.states(ticket)["remote"]
    ticket.merge_extra(merge_into_dicts={recovery.RECOVERY_KEY: {"remote": {**state, "after": _ago(1).isoformat()}}})


class TestAnOwnerCardDoesNotHoldAPlainPush(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _unpublished(self) -> bool:
        return self.slot.origin_head != self.slot.local_head

    def _held_by_the_card_alone(self, ticket: Ticket, card: DeferredQuestion, *, jobs: int = 0) -> None:
        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert (outcome.kind, f"owner question #{card.pk} pending" in outcome.reason) == ("waiting", True)
        assert (len(push_jobs()), self._unpublished()) == (jobs, True)
        assert (recovery.RECOVERY_KEY in ticket.extra, ticket.tasks.count(), _owner_questions()) == (False, 1, [card])

    def test_a_review_requested_ticket_with_a_pending_owner_question_is_pushed_and_reopened(self) -> None:
        ticket = stranded(self.slot, 823, Ticket.State.REVIEW_REQUESTED)
        card = stopped_for_input(ticket, card_dismissed=False)

        queued = _outcome_of(ticket)
        run_worker()
        applied = _outcome_of(ticket)

        ticket.refresh_from_db()
        card.refresh_from_db()
        assert queued.action.startswith("queued")
        assert self.slot.origin_head == self.slot.local_head
        assert "reopened" in applied.action
        assert (ticket.state, ticket.extra["reopened_from"]) == (
            Ticket.State.PLAN_RECORDED,
            Ticket.State.REVIEW_REQUESTED,
        )
        assert (card.answered_at, card.dismissed_at) == (None, None)

    def test_a_recorded_wait_still_holds_the_drain(self) -> None:
        ticket = stranded(self.slot, 825, Ticket.State.CODED)
        until = timezone.now() + dt.timedelta(hours=1)
        ticket.record_wait("the customer answers on Monday", until=until, set_by="example")

        outcome = _outcome_of(ticket)

        assert (outcome.kind, "the customer answers on Monday" in outcome.reason) == ("waiting", True)
        assert (push_jobs(), self._unpublished()) == ([], True)

    def test_an_operational_park_inside_its_cooldown_still_holds_the_drain(self) -> None:
        ticket = stranded(self.slot, 826, Ticket.State.CODED)
        after = (timezone.now() + dt.timedelta(minutes=10)).isoformat()
        park = {"parked": True, "failure": "the checkout was reset", "after": after}
        ticket.extra = {recovery.RECOVERY_KEY: {"checkout": park}}
        ticket.save(update_fields=["extra"])

        outcome = _outcome_of(ticket)

        assert (outcome.kind, "parked after operational recovery (checkout)" in outcome.reason) == ("waiting", True)
        assert (push_jobs(), self._unpublished()) == ([], True)

    def test_an_unreadable_remote_waits_behind_the_card_and_is_asked_once_per_cooldown_climbing_no_recovery(
        self,
    ) -> None:
        ticket = stranded(self.slot, 827, Ticket.State.PLAN_RECORDED)
        card = stopped_for_input(ticket, card_dismissed=False)
        git("remote", "set-url", "origin", str(self.root / "gone.git"), cwd=self.slot.path)

        with patch.object(live_remote, "read_live_remote", wraps=live_remote.read_live_remote) as reads:
            first = _outcome_of(ticket)
            asked_by_the_first = reads.call_count
            second = _outcome_of(ticket)
            asked_by_the_second = reads.call_count
            _let_the_remote_cooldown_pass(ticket)
            third = _outcome_of(ticket)

        ticket.refresh_from_db()
        remote = recovery.states(ticket)["remote"]
        assert [o.kind for o in (first, second, third)] == ["waiting"] * 3
        assert f"owner question #{card.pk} pending" in second.reason
        assert asked_by_the_first == asked_by_the_second == stranded_module.READ_ATTEMPTS
        assert reads.call_count == 2 * stranded_module.READ_ATTEMPTS
        assert (remote["retries"], remote["debugging"], "parked" in remote, "task" in remote) == (0, 0, False, False)
        assert dt.datetime.fromisoformat(remote["after"]) > timezone.now()
        assert (len(push_jobs()), ticket.tasks.count(), _owner_questions()) == (0, 1, [card])
        assert self._unpublished()

    def test_a_pending_sweep_ask_does_not_hold_the_push_either(self) -> None:
        ticket = stranded(self.slot, 830, Ticket.State.CODED)
        ask = asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=0, problem="The review failed.", now=timezone.now())
        ask.evidence[asks.EVIDENCE_KEY] = {}
        ask.save(update_fields=["evidence"])

        queued = _outcome_of(ticket)
        run_worker()
        later = _outcome_of(ticket)

        ask.refresh_from_db()
        assert queued.action.startswith("queued")
        assert self.slot.origin_head == self.slot.local_head
        assert (ask.answered_at, ask.dismissed_at) == (None, None)
        assert (later.kind, f"owner question #{ask.pk} (halt) pending" in later.reason) == ("waiting", True)

    def test_a_drifted_checkout_waits_behind_the_card_without_reading_the_remote_on_any_sweep(self) -> None:
        ticket = stranded(self.slot, 828, Ticket.State.PLAN_RECORDED)
        card = stopped_for_input(ticket, card_dismissed=False)
        git("checkout", "-q", "-b", "scratch", cwd=self.slot.path)

        with patch.object(live_remote, "read_live_remote", wraps=live_remote.read_live_remote) as reads:
            self._held_by_the_card_alone(ticket, card)
            self._held_by_the_card_alone(ticket, card)

        assert reads.call_count == 0

    def test_a_drifted_checkout_behind_the_card_leaves_another_checkouts_work_to_be_pushed(self) -> None:
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        git("checkout", "-q", "-b", "scratch", cwd=self.slot.path)
        second = Slot.build(self.root, repo="example-client")
        ticket = stranded(self.slot, 831, Ticket.State.PLAN_RECORDED)
        record_checkout(ticket, second, repo="example-client")
        card = stopped_for_input(ticket, card_dismissed=False)

        queued = _outcome_of(ticket)
        run_worker()

        card.refresh_from_db()
        assert queued.action.startswith("queued")
        assert second.origin_head == second.local_head
        assert (card.answered_at, card.dismissed_at) == (None, None)

    def test_a_drifted_checkout_behind_the_card_heals_no_remote_failure_it_never_read(self) -> None:
        ticket = stranded(self.slot, 832, Ticket.State.PLAN_RECORDED)
        stopped_for_input(ticket, card_dismissed=False)
        git("checkout", "-q", "-b", "scratch", cwd=self.slot.path)
        failure = {"retries": 1, "debugging": 0, "after": _ago(1).isoformat(), "failure": "the remote did not answer"}
        ticket.merge_extra(merge_into_dicts={recovery.RECOVERY_KEY: {"remote": failure}})

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert (outcome.kind, recovery.states(ticket)["remote"]) == ("waiting", failure)

    def test_a_refused_push_waits_behind_the_card_and_records_no_recovery(self) -> None:
        ticket = stranded(self.slot, 829, Ticket.State.CODED)
        self.slot.diverge_origin(self.root, name="work.txt")
        _outcome_of(ticket)
        run_worker()
        card = stopped_for_input(ticket, card_dismissed=False)

        self._held_by_the_card_alone(ticket, card, jobs=1)


class TestAParkedPushIsPushedAgainOncePerCooldown(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _parked(self, number: int, **park: object) -> Ticket:
        """A push refused for a cause outside the work, parked once recovery was spent, its cooldown passed."""
        ticket = stranded(self.slot, number, Ticket.State.CODED)
        with patch.object(push_job, "push_branch", side_effect=OSError("the push identity was refused")):
            _outcome_of(ticket)
            run_worker()
        recovery.park(ticket, "push", "The factory could not push the finished work that a slot left behind.")
        state = {**recovery.states(ticket)["push"], "after": _ago(0.1).isoformat(), **park}
        ticket.merge_extra(merge_into_dicts={recovery.RECOVERY_KEY: {"push": state}})
        self._refused_an_hour_ago()
        return ticket

    @staticmethod
    def _refused_an_hour_ago() -> None:
        DBTaskResult.objects.filter(pk__in=[job.pk for job in push_jobs()]).update(finished_at=_ago(1))

    @staticmethod
    def _park_card(ticket: Ticket) -> DeferredQuestion:
        return DeferredQuestion.objects.get(dedupe_marker=parks.park_marker(ticket.pk, "push"))

    def test_a_push_parked_for_a_cause_that_is_gone_lands_after_the_cooldown_and_its_park_settles(self) -> None:
        ticket = self._parked(840)
        card = self._park_card(ticket)

        queued = _outcome_of(ticket)
        run_worker()
        _outcome_of(ticket)

        ticket.refresh_from_db()
        card.refresh_from_db()
        assert queued.action.startswith("queued push retry")
        assert self.slot.origin_head == self.slot.local_head
        assert (card.is_pending, recovery.states(ticket), PARK_LABEL in ticket.extra.get("labels", [])) == (
            False,
            {},
            False,
        )
        assert _owner_questions() == []

    def test_a_parked_push_refused_again_waits_a_whole_cooldown_before_its_next_push(self) -> None:
        ticket = self._parked(841)

        with patch.object(push_job, "push_branch", side_effect=OSError("the push identity was refused")):
            _outcome_of(ticket)
            run_worker()
        cooled = {**recovery.states(ticket)["push"], "after": _ago(0.1).isoformat()}
        ticket.merge_extra(merge_into_dicts={recovery.RECOVERY_KEY: {"push": cooled}})
        held = _outcome_of(ticket)

        assert (len(push_jobs()), held.kind, held.reason, self._park_card(ticket).is_pending) == (
            2,
            "waiting",
            "parked after operational recovery (push)",
            True,
        )
        assert self._unpublished()

    def test_a_park_whose_push_the_checks_refused_is_never_pushed_unchanged(self) -> None:
        ticket = self._parked(842, checks_refused=True)

        outcome = _outcome_of(ticket)

        assert (outcome.kind, len(push_jobs()), self._unpublished()) == ("waiting", 1, True)
        assert recovery.states(ticket)["push"]["parked"] is True

    def _unpublished(self) -> bool:
        return self.slot.origin_head != self.slot.local_head

    def test_a_parked_remote_the_drain_reads_again_ends_its_park_and_its_card(self) -> None:
        ticket = stranded(self.slot, 843, Ticket.State.CODED)
        recovery.park(ticket, "remote", "The factory could not read the remote to see whether work was pushed.")
        state = {**recovery.states(ticket)["remote"], "after": _ago(0.1).isoformat()}
        ticket.merge_extra(merge_into_dicts={recovery.RECOVERY_KEY: {"remote": state}})
        card = DeferredQuestion.objects.get(dedupe_marker=parks.park_marker(ticket.pk, "remote"))

        queued = _outcome_of(ticket)

        ticket.refresh_from_db()
        card.refresh_from_db()
        assert queued.action.startswith("queued the push")
        assert (card.is_pending, recovery.states(ticket), PARK_LABEL in ticket.extra.get("labels", [])) == (
            False,
            {},
            False,
        )

    def test_a_healed_push_cause_leaves_the_ticket_parked_while_another_park_holds_it(self) -> None:
        ticket = stranded(self.slot, 844, Ticket.State.CODED)
        retry = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="coding"),
            phase="coding",
            status=Task.Status.COMPLETED,
        )
        TaskAttempt.objects.create(task=retry, exit_code=0, outcome=TaskAttempt.Outcome.SUCCESS)
        recovery.park(ticket, "review", "The review stopped twice on the same refusal.")
        recovery.park(ticket, "push", "The factory could not push the finished work that a slot left behind.")
        state = {**recovery.states(ticket)["push"], "task": retry.pk, "task_kind": "retry"}
        ticket.merge_extra(merge_into_dicts={recovery.RECOVERY_KEY: {"push": state}})

        recovery.reset_completed(ticket)

        ticket.refresh_from_db()
        assert {cause for cause, park in recovery.states(ticket).items() if park.get("parked")} == {"push", "review"}
        assert DeferredQuestion.objects.get(dedupe_marker=parks.park_marker(ticket.pk, "review")).is_pending
