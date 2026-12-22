"""A run that ended over unpublished commits: the factory publishes them and mints the phase they held back."""

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox.slot_hooks import SEAT_WAIT_REASON, aborted
from teatree.core.forge_push import PushOutcome
from teatree.core.forge_push_verdict import CredentialSource, PushFailure
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.task import UNPUBLISHED_CHECKOUT_KEY
from teatree.core.models.task_phase_disposition import advance_coded_ticket, advance_self_reviewed_ticket
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY
from teatree.loop.queue_drain import drain_ready_batch
from teatree.started_tickets import publish, push_job
from teatree.started_tickets import rotation as walk_rotation
from teatree.started_tickets import sweep as sweep_module
from teatree.started_tickets.verdict import Context, classify_or_skip
from teatree.utils import run
from teatree.utils.git_network_budget import DEFAULT_GIT_NETWORK_CALLS, GIT_NETWORK_CALLS_SETTING, GitNetworkBudget
from tests._stranded_fixtures import (
    BRANCH,
    OpenMergeRequest,
    Slot,
    push_jobs,
    pushes_of,
    record_open_merge_request,
    stand_no_worker_up,
    stranded,
)
from tests.teatree_core._self_review_helpers import completed_self_review, self_review_result
from tests.teatree_started_tickets.test_started_tickets import _started

_STARTED_TICKETS = Path(sweep_module.__file__).parent
_TICK = {"T3_LOOPS_TICK_SUBPROCESS": "1", GIT_NETWORK_CALLS_SETTING: str(DEFAULT_GIT_NETWORK_CALLS)}


def _spent_by_older_tickets() -> GitNetworkBudget:
    budget = GitNetworkBudget()
    with patch.dict("os.environ", _TICK):
        for _ in range(DEFAULT_GIT_NETWORK_CALLS):
            assert budget.claim("ls-remote", ["ls-remote", "origin"]) is None
    return budget


class _RoomForOne:
    """The tick has room to read one ticket and act on one: everything after is left for the next tick."""

    def __init__(self) -> None:
        self.reading = False
        self.read = 0
        self.acted = 0

    @contextmanager
    def bounded_pass(self, _seconds: float) -> Iterator[None]:
        self.reading = True
        try:
            yield
        finally:
            self.reading = False

    def spent(self) -> bool:
        return self.read >= 1 if self.reading else self.acted >= 1

    def classify(self, ticket: Ticket, ctx: Context) -> object:
        self.read += 1
        return classify_or_skip(ticket, ctx)

    def action(self, verdict: sweep_module.Verdict, *, dry_run: bool) -> str:
        self.acted += 1
        return _ACTION(verdict, dry_run=dry_run)

    @contextmanager
    def served(self) -> Iterator[None]:
        with (
            patch.object(sweep_module, "bounded_pass", side_effect=self.bounded_pass),
            patch.object(sweep_module, "pass_spent", side_effect=self.spent),
            patch.object(sweep_module, "classify_or_skip", side_effect=self.classify),
            patch.object(sweep_module, "_action", side_effect=self.action),
        ):
            yield


_ACTION = sweep_module._action


class TestAFinishedRunsUnpublishedWorkIsPublishedAndItsReviewMinted(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)
        monkeypatch.setattr(publish, "READ_BACK_PAUSE_SECONDS", 0.0)

    def _tested_over_unpublished_work(self, number: int) -> Ticket:
        return self._over_unpublished_work(number, Ticket.State.TESTED, ended="testing")

    def _over_unpublished_work(self, number: int, state: str, *, ended: str) -> Ticket:
        ticket = stranded(self.slot, number, state)
        record_open_merge_request(ticket)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id=ended),
            phase=ended,
            status=Task.Status.COMPLETED,
        )
        reason = f"1 commit(s) of {self.slot.path.name} are on no remote"
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=0, result={UNPUBLISHED_CHECKOUT_KEY: reason}
        )
        ticket.merge_extra(set_keys={UNPUBLISHED_CHECKOUT_KEY: reason, TESTED_HEAD_KEY: self.slot.local_head})
        return ticket

    def _minted_while_the_push_waits_for_the_review(self, ticket: Ticket, phase: str, pushed_before: str) -> None:
        ticket.refresh_from_db()
        assert self.slot.origin_head == pushed_before != self.slot.local_head
        assert list(ticket.tasks.filter(phase=phase).values_list("status", flat=True)) == [Task.Status.PENDING]
        assert UNPUBLISHED_CHECKOUT_KEY not in ticket.extra

    def test_one_sweep_tick_mints_the_review_its_held_push_waits_for_though_older_tickets_spent_the_tick(self) -> None:
        older = [_started(number) for number in (1500, 1501, 1502)]
        ticket = self._tested_over_unpublished_work(1532)
        before = self.slot.origin_head

        with (
            patch.dict("os.environ", _TICK),
            patch.object(run, "git_network_budget", _spent_by_older_tickets()),
            _RoomForOne().served(),
            OpenMergeRequest(self.slot.local_head).served(),
        ):
            sweep_module.sweep()

        assert [job.args_kwargs["args"][0] for job in push_jobs()] == [ticket.pk]
        assert not any(older_ticket.tasks.exists() for older_ticket in older)
        assert walk_rotation.Rotation.load().after == 0
        with OpenMergeRequest(self.slot.local_head).served():
            drain_ready_batch(max_jobs=1)
        self._minted_while_the_push_waits_for_the_review(ticket, "reviewing", before)

    def test_the_loop_lands_a_fix_round_push_once_the_review_it_waited_for_passed(self) -> None:
        ticket = stranded(self.slot, 1537, Ticket.State.PR_OPENED)
        record_open_merge_request(ticket)
        before = self.slot.origin_head

        with OpenMergeRequest(self.slot.local_head).served():
            sweep_module.sweep()
            drain_ready_batch(max_jobs=1)
            [review] = ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING)
            assert self.slot.origin_head == before
            sweep_module.sweep()
            assert len(push_jobs()) == 1
            review.status = Task.Status.COMPLETED
            review.save(update_fields=["status"])
            result = self_review_result("merge_safe", reviewed_sha=self.slot.local_head)
            TaskAttempt.objects.create(task=review, ended_at=timezone.now(), exit_code=0, result=result)
            later = timezone.now() + push_job.RETRY_COOLDOWN + timedelta(minutes=1)
            with patch("django.utils.timezone.now", side_effect=lambda: later):
                sweep_module.sweep()
                drain_ready_batch()

        assert len(push_jobs()) == 2
        assert self.slot.origin_head == self.slot.local_head

    def test_an_in_review_ticket_with_the_record_left_over_holds_no_phase_so_it_goes_in_its_turn(self) -> None:
        older = _started(1503)
        ticket = self._tested_over_unpublished_work(1534)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.PR_OPENED)

        with _RoomForOne().served(), OpenMergeRequest(self.slot.local_head).served():
            sweep_module.sweep()

        assert list(older.tasks.values_list("phase", flat=True)) == ["planning"]

    def test_held_review_rework_retests_once_when_the_push_can_run_after_waiting_for_a_seat(self) -> None:
        ticket = stranded(self.slot, 1535, Ticket.State.TESTED)
        review = completed_self_review(ticket, "hold", reviewed_sha=self.slot.local_head)
        assert not advance_self_reviewed_ticket(review, ticket)
        coding = ticket.tasks.get(phase="coding", parent_task=review)
        self.slot.commit("answer.txt")
        reason = "the rework commit is unpublished"
        coding.status = Task.Status.COMPLETED
        coding.save(update_fields=["status"])
        TaskAttempt.objects.create(
            task=coding,
            ended_at=timezone.now(),
            exit_code=0,
            result={UNPUBLISHED_CHECKOUT_KEY: reason},
        )
        ticket.merge_extra(set_keys={UNPUBLISHED_CHECKOUT_KEY: reason})
        assert advance_coded_ticket(coding, ticket)
        assert drain_ready_batch(max_jobs=1) == 1  # acknowledge the completed coding task
        assert not ticket.tasks.filter(phase="testing").exists()
        waited = PushOutcome(
            ok=False,
            branch=BRANCH,
            remote="origin",
            credential_source=CredentialSource.OVERLAY_ROUTE,
            failure=PushFailure.GATE_ABORTED,
            detail=aborted(SEAT_WAIT_REASON).detail,
        )
        with OpenMergeRequest(self.slot.local_head).served():
            sweep_module.sweep()
            with patch.object(push_job, "push_branch", return_value=waited):
                assert drain_ready_batch(max_jobs=1) == 1
            [attempt] = push_jobs()
            assert pushes_of(attempt)[0]["seat_wait"]
            assert not ticket.tasks.filter(phase="testing").exists()
            sweep_module.sweep()
            sweep_module.sweep()
            assert len(push_jobs()) == 2
            drain_ready_batch(max_jobs=1)
            sweep_module.sweep()

        ticket.refresh_from_db()
        assert self.slot.origin_head == self.slot.local_head
        assert UNPUBLISHED_CHECKOUT_KEY not in ticket.extra
        assert list(ticket.tasks.filter(phase="testing").values_list("status", flat=True)) == [Task.Status.PENDING]

    def test_a_hand_publish_waits_for_the_review_it_mints_and_lands_once_that_review_passed(self) -> None:
        ticket = self._tested_over_unpublished_work(1533)
        before, said = self.slot.origin_head, StringIO()

        with OpenMergeRequest(self.slot.local_head).served():
            call_command("started_tickets", "publish", str(ticket.pk), stdout=said)
            self._minted_while_the_push_waits_for_the_review(ticket, "reviewing", before)
            completed_self_review(ticket, "merge_safe", reviewed_sha=self.slot.local_head)
            call_command("started_tickets", "publish", str(ticket.pk), stdout=StringIO())

        assert "waits for its ticket's review of that head" in said.getvalue()
        assert self.slot.origin_head == self.slot.local_head

    def test_a_coded_rework_on_an_open_request_mints_its_testing_while_the_push_waits_for_the_review(self) -> None:
        ticket = self._over_unpublished_work(1536, Ticket.State.CODED, ended="coding")
        before = self.slot.origin_head

        with OpenMergeRequest(self.slot.local_head).served():
            call_command("started_tickets", "publish", str(ticket.pk), stdout=StringIO())

        self._minted_while_the_push_waits_for_the_review(ticket, "testing", before)


def _calls_in(function: ast.FunctionDef, name: str) -> int:
    return sum(
        isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == name
        for node in ast.walk(function)
    )


def test_every_publish_reaches_the_forge_and_frees_the_held_phase_through_one_function() -> None:
    callers: dict[str, list[str]] = {"_under_reservation": [], "_release_held_phase": []}
    for module in sorted(_STARTED_TICKETS.glob("*.py")):
        for function in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef):
                for name, found in callers.items():
                    found.extend([f"{module.stem}.{function.name}"] * _calls_in(function, name))

    assert callers == {"_under_reservation": ["push_job._published"], "_release_held_phase": ["push_job._published"]}
