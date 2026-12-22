"""The long push runs in the worker, under one reservation, and its recorded outcome drives what the tick does next."""

import contextlib
import datetime as dt
import os
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agent_sandbox.push_gates import GATES_BUDGET_SECONDS
from teatree.core import forge_push
from teatree.core.forge_push import PUSH_TIMEOUT_SECONDS, VERIFY_TIMEOUT_SECONDS, PushOutcome
from teatree.core.forge_push_verdict import CredentialSource, PushFailure
from teatree.core.merge.partial_merge import MergedPrReading, PrLink
from teatree.core.modelkit.advisory_lock import advisory_session_claim
from teatree.core.models import ConfigSetting, LoopLease, PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.push.factory_commit_identity import SETTING_KEY
from teatree.core.review.approved_head import APPROVAL_UNREAD, HEAD_UNREAD, NOTHING_TO_PUSH, QUEUE_UNREAD
from teatree.forge_client import forge_merged_lookup
from teatree.forge_client.forge_merged_lookup import MergedRead
from teatree.started_tickets import (
    banned_line_rewrite,
    branch_replacement,
    drain,
    parks,
    push_asks,
    push_job,
    push_seam,
    recovery,
)
from teatree.started_tickets.sweep import sweep
from teatree.utils import git_forge
from tests._stranded_fixtures import (
    BRANCH,
    Slot,
    git,
    push_jobs,
    pushes_of,
    record_checkout,
    record_open_merge_request,
    run_worker,
    stand_no_worker_up,
    stranded,
)
from tests.teatree_started_tickets.test_started_tickets import _outcome_of, _owner_questions, _pending, _started


def _nothing() -> None:
    return None


def _real_push_around(
    *, before: Callable[[], None] = _nothing, after: Callable[[], None] = _nothing
) -> Callable[..., PushOutcome]:
    """The real ``push_branch``, with something to do just before and just after the git push."""
    real = push_job.push_branch

    def push(**given: object) -> PushOutcome:
        before()
        outcome = real(**given)
        after()
        return outcome

    return push


_MERGE_SHA = "c" * 40
_PULL = "https://github.com/acme/app/pull/7"


@contextlib.contextmanager
def _forge_shows_merged_at(head: str | None) -> Iterator[None]:
    """The forge: the branch's request merged at *head*, leaving nothing of its issue open; ``None``: not merged."""

    def lookup(repo: str, branch: str, *, state: str = "merged") -> dict[str, object] | None:
        if head is None or state != "merged":
            return None
        return {
            "iid": 9,
            "state": "merged",
            "source_branch": branch,
            "sha": head,
            "merge_commit_sha": _MERGE_SHA,
            "web_url": "https://gitlab.com/example-group/example-product/-/merge_requests/9",
        }

    with (
        patch("teatree.forge_client.forge_merged_lookup.merged_request", side_effect=lookup),
        patch(
            "teatree.core.merge.partial_merge.read_merged_pr_at",
            lambda _ticket, _latest: (MergedPrReading(PrLink.CLOSING), ""),
        ),
    ):
        yield


class TestThePushRunsInTheWorker(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def test_the_worker_holds_its_reservation_for_longer_than_a_push_can_run_and_hands_it_back(self) -> None:
        ticket = stranded(self.slot, 830, Ticket.State.CODED)
        _outcome_of(ticket)
        name = push_job.reservation_name(ticket.pk)
        left: list[dt.timedelta] = []

        def note_reservation_left() -> None:
            left.append(LoopLease.objects.get(name=name).lease_expires_at - timezone.now())

        with patch.object(push_job, "push_branch", _real_push_around(before=note_reservation_left)):
            run_worker()

        assert left[0] > dt.timedelta(seconds=GATES_BUDGET_SECONDS + PUSH_TIMEOUT_SECONDS + VERIFY_TIMEOUT_SECONDS)
        assert LoopLease.objects.get(name=name).owner == ""

    def test_a_dead_workers_unexpired_reservation_does_not_stop_the_next_worker(self) -> None:
        ticket = stranded(self.slot, 1830, Ticket.State.CODED)
        name = push_job.reservation_name(ticket.pk)
        assert LoopLease.objects.acquire(name, owner="a" * 32, lease_seconds=push_job.RESERVATION_SECONDS)
        assert push_job.push_in_flight(ticket.pk) is None

        _outcome_of(ticket)
        run_worker()

        assert self.slot.origin_head == self.slot.local_head
        assert LoopLease.objects.get(name=name).owner == ""

    def test_an_active_session_keeps_its_push_even_when_the_lease_is_gone(self) -> None:
        ticket = stranded(self.slot, 1831, Ticket.State.CODED)
        with advisory_session_claim(push_job.reservation_name(ticket.pk)) as held:
            assert held
            _outcome_of(ticket)
            run_worker()
            assert self.slot.origin_head != self.slot.local_head
            [job] = push_jobs()
            assert "reservation" in str(pushes_of(job)[0]["detail"])

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_a_push_its_merge_request_merged_since_is_not_reopened_and_the_ticket_ends_merged(self) -> None:
        ticket = stranded(self.slot, 880, Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url="https://gitlab.com/example-group/example-product/-/merge_requests/9",
            repo="example-group/example-product",
            iid="9",
        )
        tip = self.slot.local_head

        with _forge_shows_merged_at(None):
            _outcome_of(ticket)
            run_worker()
        assert len(push_jobs()) == 1

        with _forge_shows_merged_at(tip):
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert "reopened_from" not in (ticket.extra or {})
        assert ticket.extra["forge_merge_evidence"]["merged_sha"] == _MERGE_SHA
        assert push_job.acted_on(ticket) == str(push_jobs()[0].id)

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_a_settlement_interrupted_before_its_end_leaves_the_push_owed_and_the_next_sweep_finishes_it(self) -> None:
        ticket = stranded(self.slot, 882, Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(ticket, iid=9)
        tip = self.slot.local_head
        with _forge_shows_merged_at(None):
            _outcome_of(ticket)
            run_worker()
        [job] = push_jobs()

        with (
            _forge_shows_merged_at(tip),
            patch.object(drain, "settle_merged_or_closed", side_effect=RuntimeError("the worker was stopped")),
        ):
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert push_job.acted_on(ticket) != str(job.id)
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

        with _forge_shows_merged_at(tip):
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert push_job.acted_on(ticket) == str(job.id)

    def test_the_dry_run_names_a_push_a_merged_request_already_holds_and_settles_nothing(self) -> None:
        ticket = stranded(self.slot, 881, Ticket.State.REVIEW_REQUESTED)
        tip = self.slot.local_head
        with _forge_shows_merged_at(None):
            _outcome_of(ticket)
            run_worker()
        [job] = push_jobs()

        with _forge_shows_merged_at(tip):
            [outcome] = [o for o in sweep(dry_run=True) if o.ticket == ticket.pk]

        ticket.refresh_from_db()
        assert outcome.action == f"would mark job {str(job.id)[:8]} done: the push added nothing to its merge request"
        assert (ticket.state, push_job.acted_on(ticket)) == (Ticket.State.REVIEW_REQUESTED, "")

    def test_the_push_carries_the_marker_that_keeps_the_ensure_pr_hook_from_opening_a_pull_request(self) -> None:
        stranded(self.slot, 831, Ticket.State.CODED)
        sweep()

        with patch.object(git_forge, "run_bounded_group", wraps=git_forge.run_bounded_group) as sent:
            run_worker()

        pushes = [call for call in sent.call_args_list if "--set-upstream" in call.args[0]]
        assert [call.kwargs["env"].get(forge_push.SHIP_PUSH_ENV) for call in pushes] == ["1"]

    def test_a_push_the_remote_answers_with_another_commit_is_not_counted_as_landed(self) -> None:
        ticket = stranded(self.slot, 853, Ticket.State.CODED)
        _outcome_of(ticket)
        answered = PushOutcome(
            ok=True,
            branch=BRANCH,
            remote="origin",
            credential_source=CredentialSource.OVERLAY_ROUTE,
            pushed_sha="f" * 40,
        )

        with patch.object(push_job, "push_branch", return_value=answered):
            run_worker()

        [push] = pushes_of(push_jobs()[0])
        assert (push["landed"], "ffffffff" in push["detail"]) == (False, True)

    def test_a_push_does_not_send_a_commit_added_after_the_queued_tip_check(self) -> None:
        ticket = stranded(self.slot, 1853, Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(ticket)
        original_remote = self.slot.origin_head
        queued = self.slot.local_head
        push_job.queue(ticket.pk, [push_job.Request(path=str(self.slot.path), branch=BRANCH, sha=queued)])

        with patch.object(push_job, "push_branch", _real_push_around(before=lambda: self.slot.commit("advanced.txt"))):
            run_worker()

        [push] = pushes_of(push_jobs()[0])
        assert self.slot.local_head != queued
        assert self.slot.origin_head == original_remote
        assert not push["landed"]
        assert "moved since its commit was judged" in push["detail"]

    def test_a_second_sweep_while_the_job_waits_in_the_queue_queues_nothing(self) -> None:
        ticket = stranded(self.slot, 832, Ticket.State.CODED)
        _outcome_of(ticket)

        again = _outcome_of(ticket)

        assert (again.kind, len(push_jobs())) == ("waiting", 1)

    def test_a_tick_that_dies_after_queueing_leaves_a_job_the_worker_runs_and_the_next_sweep_reopens_from(
        self,
    ) -> None:
        ticket = stranded(self.slot, 833, Ticket.State.REVIEW_REQUESTED)
        real = push_job.queue

        def queue_then_die(ticket_id: int, requests: Iterable[push_job.Request]) -> str:
            real(ticket_id, requests)
            raise KeyboardInterrupt

        with patch.object(push_job, "queue", queue_then_die), pytest.raises(KeyboardInterrupt):
            sweep()
        assert self.slot.origin_head != self.slot.local_head

        run_worker()
        reopened = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert self.slot.origin_head == self.slot.local_head
        assert "reopened" in reopened.action
        assert ticket.state == Ticket.State.PLAN_RECORDED

    def test_a_job_the_worker_just_claimed_holds_the_ticket_before_it_takes_its_reservation(self) -> None:
        ticket = stranded(self.slot, 856, Ticket.State.CODED)
        _outcome_of(ticket)
        [job] = push_jobs()
        DBTaskResult.objects.filter(pk=job.pk).update(status="RUNNING", started_at=timezone.now())

        again = _outcome_of(ticket)

        assert (again.kind, len(push_jobs())) == ("waiting", 1)
        with patch.object(timezone, "now", return_value=timezone.now() + dt.timedelta(minutes=4)):
            assert _outcome_of(ticket).action.startswith("queued")
            assert len(push_jobs()) == 2

    def test_a_fresh_running_job_with_a_dead_session_no_longer_pins_the_ticket(self) -> None:
        ticket = stranded(self.slot, 1832, Ticket.State.CODED)
        _outcome_of(ticket)
        [job] = push_jobs()
        DBTaskResult.objects.filter(pk=job.pk).update(status="RUNNING", started_at=timezone.now())
        name = push_job.reservation_name(ticket.pk)
        assert LoopLease.objects.acquire(name, owner="b" * 32, lease_seconds=push_job.RESERVATION_SECONDS)
        with advisory_session_claim(name) as held:
            assert held
            assert _outcome_of(ticket).kind == "waiting"

        with CaptureQueriesContext(connection) as queries:
            assert _outcome_of(ticket).action.startswith("queued")
        assert len(push_jobs()) == 2
        assert not any("pg_try_advisory_lock" in query["sql"] for query in queries)

    def test_a_worker_returning_its_verdict_holds_the_ticket_until_the_queue_records_it(self) -> None:
        ticket = stranded(self.slot, 1833, Ticket.State.CODED)
        _outcome_of(ticket)
        [job] = push_jobs()
        DBTaskResult.objects.filter(pk=job.pk).update(status="RUNNING", started_at=timezone.now())
        name = push_job.reservation_name(ticket.pk)
        with advisory_session_claim(name) as held:
            assert held
            assert LoopLease.objects.acquire(name, owner="worker", lease_seconds=push_job.RESERVATION_SECONDS)
            assert LoopLease.objects.release(name, owner="worker")
        assert _outcome_of(ticket).kind == "waiting"
        assert len(push_jobs()) == 1

        with patch.object(timezone, "now", return_value=timezone.now() + dt.timedelta(minutes=4)):
            assert _outcome_of(ticket).action.startswith("queued")
            assert len(push_jobs()) == 2

    def test_the_worker_can_record_a_long_push_before_another_sweep_retries_it(self) -> None:
        ticket = stranded(self.slot, 1834, Ticket.State.CODED)
        _outcome_of(ticket)
        [job] = push_jobs()
        DBTaskResult.objects.filter(pk=job.pk).update(status="RUNNING", started_at=timezone.now())
        clock = {"now": timezone.now()}

        def take_its_time() -> None:
            clock["now"] += dt.timedelta(minutes=35)

        with (
            patch.object(timezone, "now", lambda: clock["now"]),
            patch.object(push_job, "push_branch", _real_push_around(before=take_its_time)),
        ):
            push_job.push_now(ticket.pk, job.task_result.args[1])
            assert push_job.push_in_flight(ticket.pk)
            clock["now"] += dt.timedelta(minutes=4)
            assert not push_job.push_in_flight(ticket.pk)

    def test_a_worker_that_died_mid_push_does_not_pin_the_ticket_behind_its_job(self) -> None:
        ticket = stranded(self.slot, 834, Ticket.State.CODED)
        _outcome_of(ticket)
        [job] = push_jobs()
        DBTaskResult.objects.filter(pk=job.pk).update(
            status="RUNNING", started_at=timezone.now() - dt.timedelta(hours=2)
        )

        again = _outcome_of(ticket)

        assert again.action.startswith("queued")
        assert len(push_jobs()) == 2

    def test_a_checkout_that_left_the_branch_since_the_push_was_queued_is_not_pushed(self) -> None:
        ticket = stranded(self.slot, 854, Ticket.State.CODED)
        _outcome_of(ticket)
        git("checkout", "-q", "-b", "scratch", cwd=self.slot.path)

        run_worker()

        [push] = pushes_of(push_jobs()[0])
        assert self.slot.origin_head != self.slot.local_head
        assert (push["landed"], "left the ticket's branch" in push["detail"]) == (False, True)

    def test_a_job_that_finished_without_a_record_enters_operational_recovery(self) -> None:
        ticket = stranded(self.slot, 855, Ticket.State.CODED)
        _outcome_of(ticket)
        [job] = push_jobs()
        DBTaskResult.objects.filter(pk=job.pk).update(status="SUCCESSFUL", finished_at=timezone.now(), return_value={})

        asked = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "cooling down" in asked.action
        assert "left no record" in ticket.extra[recovery.RECOVERY_KEY]["push"]["failure"]
        assert _owner_questions() == []

    def test_a_push_that_raises_in_the_worker_is_recorded_for_automatic_recovery(self) -> None:
        ticket = stranded(self.slot, 835, Ticket.State.REVIEW_REQUESTED)
        _outcome_of(ticket)

        with patch.object(push_job, "push_branch", side_effect=OSError("disk gone")):
            run_worker()
        asked = _outcome_of(ticket)
        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "cooling down" in asked.action
        assert "disk gone" in ticket.extra[recovery.RECOVERY_KEY]["push"]["failure"]
        assert (len(_owner_questions()), ticket.state) == (0, Ticket.State.REVIEW_REQUESTED)

    def test_an_outcome_already_acted_on_is_not_acted_on_again_when_the_ticket_is_back_in_review(self) -> None:
        ticket = stranded(self.slot, 850, Ticket.State.REVIEW_REQUESTED)
        _outcome_of(ticket)
        run_worker()
        _outcome_of(ticket)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_REQUESTED)

        again = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "reopened" not in again.action
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_a_refused_push_is_queued_again_once_the_cooldown_has_passed(self) -> None:
        ticket = stranded(self.slot, 851, Ticket.State.CODED)
        self.slot.diverge_origin(self.root, name="work.txt")
        _outcome_of(ticket)
        run_worker()
        _outcome_of(ticket)
        within = _outcome_of(ticket)
        ticket.refresh_from_db()
        after = dt.datetime.fromisoformat(ticket.extra[recovery.RECOVERY_KEY]["push"]["after"])
        with patch("django.utils.timezone.now", return_value=after + dt.timedelta(seconds=1)):
            later = _outcome_of(ticket)

        assert "cooling down" in within.action
        assert later.action.startswith("queued")
        assert len(push_jobs()) == 2

    def test_a_retry_pushes_the_current_tip_after_the_queued_tip_moved(self) -> None:
        ticket = stranded(self.slot, 858, Ticket.State.CODED)
        _outcome_of(ticket)
        queued = self.slot.local_head
        self.slot.commit("advanced.txt")
        run_worker()

        [refused] = pushes_of(push_jobs()[0])
        assert refused["sha"] == queued
        assert "moved since its tip was read" in refused["detail"]
        assert self.slot.origin_head != self.slot.local_head
        _outcome_of(ticket)
        ticket.refresh_from_db()
        after = dt.datetime.fromisoformat(ticket.extra[recovery.RECOVERY_KEY]["push"]["after"])
        self.slot.commit("finished.txt")

        with patch.object(timezone, "now", return_value=after + dt.timedelta(seconds=1)):
            retried = _outcome_of(ticket)
            assert retried.action.startswith("queued push retry")
            run_worker()

        [pushed] = pushes_of(push_jobs()[-1])
        assert pushed["sha"] == self.slot.local_head
        assert pushed["landed"]
        assert self.slot.origin_head == self.slot.local_head
        assert _outcome_of(ticket).action.startswith("scheduled testing task")
        assert _owner_questions() == []

    def test_a_job_the_worker_failed_to_finish_enters_recovery_with_the_failure(self) -> None:
        ticket = stranded(self.slot, 852, Ticket.State.CODED)
        _outcome_of(ticket)
        [job] = push_jobs()
        DBTaskResult.objects.filter(pk=job.pk).update(
            status="FAILED",
            finished_at=timezone.now(),
            exception_class_path="builtins.OSError",
            traceback="Traceback (most recent call last):\nOSError: disk gone",
        )

        asked = _outcome_of(ticket)
        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "cooling down" in asked.action
        assert "disk gone" in ticket.extra[recovery.RECOVERY_KEY]["push"]["failure"]
        assert len(_owner_questions()) == 0

    def test_repeated_refused_push_jobs_retry_then_debug_then_park_once_without_an_owner_card(self) -> None:
        ticket = stranded(self.slot, 857, Ticket.State.CODED)
        self.slot.diverge_origin(self.root, name="work.txt")
        _outcome_of(ticket)
        run_worker()
        _outcome_of(ticket)

        for attempt in range(1, 8):
            ticket.refresh_from_db()
            after = dt.datetime.fromisoformat(ticket.extra[recovery.RECOVERY_KEY]["push"]["after"])
            with patch("django.utils.timezone.now", return_value=after + dt.timedelta(seconds=1)):
                outcome = _outcome_of(ticket)
                if attempt <= 3:
                    assert outcome.action.startswith("queued push retry")
                    run_worker()
                elif attempt <= 6:
                    [task] = _pending(ticket)
                    assert task.phase == "debugging"
                    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
                    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="Still broken")
                else:
                    assert outcome.action.startswith("parked")
                assert _owner_questions() == []
        for _ in range(3):
            assert _outcome_of(ticket).kind == "waiting"
        ticket.refresh_from_db()
        assert len(push_jobs()) == 4
        assert ticket.context.count("Operational recovery exhausted") == 1
        assert DeferredQuestion.internal_pending().count() == 1
        assert ticket.extra["labels"] == [recovery.PARK_LABEL]

    def _refused_by_the_checks(self, detail: str) -> PushOutcome:
        return PushOutcome(
            ok=False,
            branch=BRANCH,
            remote="origin",
            credential_source=CredentialSource.OVERLAY_ROUTE,
            detail=detail,
            failure=PushFailure.GATE_REFUSED,
        )

    def _when_due(self, ticket: Ticket) -> str:
        ticket.refresh_from_db()
        after = dt.datetime.fromisoformat(ticket.extra[recovery.RECOVERY_KEY]["push"]["after"])
        with patch("django.utils.timezone.now", return_value=after + dt.timedelta(seconds=1)):
            return _outcome_of(ticket).action

    def test_a_push_the_checks_refuse_is_repaired_three_times_then_parked_on_one_card(self) -> None:
        ticket = self._parked_on_its_card_and_answered(parks.REPAIR_AGAIN)

        assert "Operational recovery released (push)" in ticket.context
        assert not ticket.extra.get(recovery.RECOVERY_KEY, {}).get("push", {}).get("parked", False)
        assert recovery.PARK_LABEL not in ticket.extra.get("labels", [])

    def test_leaving_a_refused_push_to_the_factory_releases_its_park(self) -> None:
        ticket = self._parked_on_its_card_and_answered("Your call.")

        assert "Operational recovery released (push)" in ticket.context
        assert recovery.PARK_LABEL not in ticket.extra.get("labels", [])
        assert not push_asks.gates_waived(ticket, branch=BRANCH, sha=self.slot.local_head)

    def test_the_investigate_answer_on_that_card_releases_the_park_and_sends_the_ticket_to_a_debugging_run(
        self,
    ) -> None:
        ticket = self._parked_on_its_card_and_answered(parks.INVESTIGATE_FIRST)

        assert "Operational recovery released (push)" in ticket.context
        assert recovery.PARK_LABEL not in ticket.extra.get("labels", [])
        [task] = _pending(ticket)
        assert task.phase == "debugging"
        assert task.execution_reason.startswith("An admin asked to investigate operational failure (push).")

    def _parked_on_its_card_and_answered(self, answer: str) -> Ticket:
        ticket = stranded(self.slot, 858, Ticket.State.CODED)
        refused = self._refused_by_the_checks("refuse: commit 1234567890 carries `Closes #12` (closing-reference)")
        with patch.object(push_job, "push_branch", return_value=refused):
            _outcome_of(ticket)
            run_worker()
            _outcome_of(ticket)

            for _ in range(recovery.MAX_ATTEMPTS):
                assert self._when_due(ticket).startswith("scheduled debugging task")
                [task] = _pending(ticket)
                DBTaskResult.objects.ready().filter(task_path__endswith="execute_task").delete()
                Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
                TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
                assert self._when_due(ticket).startswith("queued push retry")
                run_worker()

            assert self._when_due(ticket).startswith("parked")
            [card] = _owner_questions()
            ticket.refresh_from_db()
            # the park ran on the clock the cooldowns moved forward; every later pass and the answer come after it
            parked_at = dt.datetime.fromisoformat(ticket.extra[recovery.RECOVERY_KEY]["push"]["parked_at"])
            for hours in (1, 25, 49):
                with patch("django.utils.timezone.now", return_value=parked_at + dt.timedelta(hours=hours)):
                    assert _outcome_of(ticket).kind == "waiting"

            ticket.refresh_from_db()
            push = ticket.extra[recovery.RECOVERY_KEY]["push"]
            assert (push["retries"], push["debugging"]) == (0, recovery.MAX_ATTEMPTS)
            assert len(push_jobs()) == 1 + recovery.MAX_ATTEMPTS
            assert ticket.context.count("Operational recovery exhausted") == 1
            assert _owner_questions() == [card]
            assert card.dedupe_marker == f"factory-recovery:{ticket.pk}:push"
            assert DeferredQuestion.internal_pending().count() == 0

            with patch("django.utils.timezone.now", return_value=parked_at + dt.timedelta(hours=50)):
                card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
                _outcome_of(ticket)

        ticket.refresh_from_db()
        return ticket

    def test_control_a_push_held_for_an_admins_answer_is_pushed_again_and_never_repaired(self) -> None:
        ticket = stranded(self.slot, 859, Ticket.State.CODED)
        with patch.object(push_job, "push_branch", return_value=self._refused_by_the_checks(push_seam.WAITING)):
            _outcome_of(ticket)
            run_worker()
            _outcome_of(ticket)

            assert self._when_due(ticket).startswith("queued push retry")

        assert not ticket.tasks.filter(phase="debugging").exists()

    def test_a_push_held_by_its_merge_requests_head_is_never_repaired(self) -> None:
        held = (
            f"{NOTHING_TO_PUSH}: a-colleague approved cccccccc, and a push would reset it",
            f"{APPROVAL_UNREAD}{_PULL} could not be read (reading login); the push waits",
            f"{QUEUE_UNREAD}{_PULL} could not be read; the push waits",
            f"{HEAD_UNREAD}{_PULL} could not be read; the push waits",
        )
        for number, detail in enumerate(held, start=860):
            with self.subTest(detail=detail):
                ticket = stranded(self.slot, number, Ticket.State.CODED)
                with patch.object(push_job, "push_branch", return_value=self._refused_by_the_checks(detail)):
                    _outcome_of(ticket)
                    run_worker()
                    _outcome_of(ticket)

                    assert self._when_due(ticket).startswith("queued push retry")

                assert not ticket.tasks.filter(phase="debugging").exists()


_CO_AUTHOR = "Co-Authored-By: Some Model <model@example.test>"


class TestTheFactoryRemovesABannedLineFromItsOwnUnmergedBranch(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)
        monkeypatch.setattr(os, "environ", dict(os.environ))

    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value(SETTING_KEY, "t <t@example.test>")

    def _commit(self, name: str, message: str, *, author: str = "") -> None:
        (self.slot.path / name).write_text(f"{name}\n")
        git("add", name, cwd=self.slot.path)
        name_part, _, email_part = author.partition(" <")
        who = ("-c", f"user.name={name_part}", "-c", f"user.email={email_part.rstrip('>')}") if author else ()
        git(*who, "commit", "-q", "-m", message, cwd=self.slot.path)

    def _publish(self) -> str:
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        return self.slot.origin_head

    def _remote_messages(self) -> str:
        return git("log", "--format=%B", f"main..{BRANCH}", cwd=self.slot.origin)

    def _on_the_remote(self, sha: str) -> bool:
        listed = git("branch", "--contains", sha, "--list", BRANCH, cwd=self.slot.origin)
        return bool(listed)

    def _push(self, number: int, *, merged: MergedRead | None = None) -> Ticket:
        ticket = stranded(self.slot, number, Ticket.State.CODED)
        with patch.object(forge_merged_lookup, "read_merged_request", return_value=merged or MergedRead()):
            _outcome_of(ticket)
            run_worker()
        ticket.refresh_from_db()
        return ticket

    def test_a_banned_line_already_on_the_remote_is_removed_and_the_pushed_copy_replaced_with_a_lease(self) -> None:
        self._commit("pushed.txt", f"feat: pushed\n\n{_CO_AUTHOR}")
        replaced = self._publish()
        self.slot.commit("later.txt")
        tree = git("rev-parse", f"{BRANCH}^{{tree}}", cwd=self.slot.path)

        ticket = self._push(890)

        assert self.slot.origin_head == self.slot.local_head
        assert git("rev-parse", f"{BRANCH}^{{tree}}", cwd=self.slot.origin) == tree
        assert ("Co-Authored-By" in self._remote_messages(), "feat: pushed" in self._remote_messages()) == (False, True)
        [entry] = ticket.extra[banned_line_rewrite.REWRITES_KEY]
        assert (entry["replaces"], entry["with"]) == (replaced, self.slot.origin_head)
        assert git("rev-parse", branch_replacement.kept_ref(BRANCH, replaced), cwd=self.slot.path) == replaced
        assert _owner_questions() == []

    def test_a_replacement_whose_push_did_not_land_is_offered_again_with_the_same_lease_and_written_once(self) -> None:
        self._commit("pushed.txt", f"feat: pushed\n\n{_CO_AUTHOR}")
        replaced = self._publish()
        ticket = stranded(self.slot, 897, Ticket.State.CODED)
        path = str(self.slot.path)

        with patch.object(forge_merged_lookup, "read_merged_request", return_value=MergedRead()):
            first = banned_line_rewrite.rewritten(ticket, path=path, name=BRANCH)
            again = banned_line_rewrite.rewritten(ticket, path=path, name=BRANCH)

        ticket.refresh_from_db()
        assert (first.sha, first.replaces, first.refusal) == (self.slot.local_head, replaced, "")
        assert again == first
        assert len(ticket.extra[banned_line_rewrite.REWRITES_KEY]) == 1
        assert self.slot.origin_head == replaced

    def test_a_banned_line_only_in_new_commits_is_removed_and_the_push_only_adds(self) -> None:
        before = self.slot.origin_head
        self._commit("new.txt", f"fix: new\n\n{_CO_AUTHOR}")

        ticket = self._push(891)

        assert self.slot.origin_head == self.slot.local_head
        assert self._on_the_remote(before)
        assert "Co-Authored-By" not in self._remote_messages()
        assert banned_line_rewrite.REWRITES_KEY not in ticket.extra

    def test_a_branch_holding_a_persons_commit_is_never_rewritten(self) -> None:
        self._commit("theirs.txt", f"feat: theirs\n\n{_CO_AUTHOR}", author="A Colleague <colleague@example.test>")
        theirs = self._publish()
        self.slot.commit("later.txt")

        self._push(892)

        assert self.slot.origin_head == self.slot.local_head
        assert self._on_the_remote(theirs)
        assert "Co-Authored-By" in self._remote_messages()

    def _not_rewritten_when_the_forge_answers(self, number: int, answer: MergedRead) -> None:
        self._commit("pushed.txt", f"feat: pushed\n\n{_CO_AUTHOR}")
        pushed = self._publish()
        self.slot.commit("later.txt")

        ticket = self._push(number, merged=answer)

        assert self._on_the_remote(pushed)
        assert banned_line_rewrite.REWRITES_KEY not in ticket.extra

    def test_a_branch_with_a_merged_merge_request_is_never_rewritten(self) -> None:
        self._not_rewritten_when_the_forge_answers(
            893, MergedRead({"iid": 9, "state": "merged", "source_branch": BRANCH})
        )

    def test_a_branch_whose_forge_cannot_say_whether_it_merged_is_never_rewritten(self) -> None:
        self._not_rewritten_when_the_forge_answers(894, MergedRead(failure="the merge requests could not be read"))

    def test_a_remote_that_gained_a_colleagues_commit_is_never_overwritten(self) -> None:
        self._commit("pushed.txt", f"feat: pushed\n\n{_CO_AUTHOR}")
        self._publish()
        other = self.root / "colleague"
        git("clone", "-q", "-b", BRANCH, str(self.slot.origin), str(other), cwd=self.root)
        (other / "theirs.txt").write_text("theirs\n")
        git("add", "theirs.txt", cwd=other)
        git(
            "-c",
            "user.name=A Colleague",
            "-c",
            "user.email=colleague@example.test",
            "commit",
            "-qm",
            "theirs",
            cwd=other,
        )
        git("push", "-q", "origin", BRANCH, cwd=other)
        gained = self.slot.origin_head
        self.slot.commit("later.txt")

        ticket = self._push(895)

        assert self._on_the_remote(gained)
        assert banned_line_rewrite.REWRITES_KEY not in ticket.extra

    def test_the_default_branch_is_never_rewritten(self) -> None:
        ticket = stranded(self.slot, 896, Ticket.State.CODED)
        main = git("rev-parse", "main", cwd=self.slot.path)

        rewrite = banned_line_rewrite.rewritten(ticket, path=str(self.slot.path), name="main")

        assert "default branch" in rewrite.refusal
        assert (rewrite.sha, git("rev-parse", "main", cwd=self.slot.path)) == ("", main)


class TestOneReservationCoversTheWholeDrain(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slots(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.first = Slot.build(tmp_path)
        self.second = Slot.build(tmp_path, repo="example-translations")
        stand_no_worker_up(tmp_path, monkeypatch)

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_a_second_sweep_during_either_of_two_slow_pushes_queues_and_pushes_nothing(self) -> None:
        ticket = _started(840, state=Ticket.State.CODED)
        record_open_merge_request(ticket)
        record_checkout(ticket, self.first)
        record_checkout(ticket, self.second, repo="example-translations")
        _outcome_of(ticket)
        elapsed = [dt.timedelta(seconds=PUSH_TIMEOUT_SECONDS), dt.timedelta(seconds=1000)]
        clock = {"skew": dt.timedelta()}
        real_now = timezone.now
        during: list[tuple[str, int]] = []

        def take_its_time_while_the_tick_sweeps() -> None:
            clock["skew"] += elapsed[len(during)]
            sweep_outcome = _outcome_of(ticket)
            during.append((sweep_outcome.kind, len(push_jobs())))

        with (
            patch.object(timezone, "now", lambda: real_now() + clock["skew"]),
            patch.object(push_job, "push_branch", _real_push_around(before=take_its_time_while_the_tick_sweeps)),
        ):
            run_worker()

        assert during == [("waiting", 1), ("waiting", 1)]
        assert self.first.origin_head == self.first.local_head
        assert self.second.origin_head == self.second.local_head
        assert LoopLease.objects.get(name=push_job.reservation_name(ticket.pk)).owner == ""

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_a_reservation_another_holder_took_over_stops_the_drain_before_the_next_push(self) -> None:
        ticket = _started(841, state=Ticket.State.CODED)
        record_open_merge_request(ticket)
        record_checkout(ticket, self.first)
        record_checkout(ticket, self.second, repo="example-translations")
        _outcome_of(ticket)
        name = push_job.reservation_name(ticket.pk)

        def another_run_takes_the_reservation() -> None:
            LoopLease.objects.filter(name=name).update(owner="someone-else")

        with patch.object(push_job, "push_branch", _real_push_around(after=another_run_takes_the_reservation)):
            run_worker()

        [job] = push_jobs()
        landed, lost = pushes_of(job)
        assert (landed["landed"], lost["landed"]) == (True, False)
        assert "reservation" in lost["detail"]
        assert (self.first.origin_head == self.first.local_head, self.second.origin_head != self.second.local_head) == (
            True,
            True,
        )
