"""What a run committed reaches its own factory branch through the push job, however the run ended."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.test import TestCase
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agents.interrupted_work import keep_interrupted_work
from teatree.core.forge_push import PushOutcome
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import CredentialSource
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.worktree_occupancy import acquire
from teatree.loop.queue_drain import drain_ready_batch
from teatree.started_tickets import push_job
from tests._stranded_fixtures import (
    BRANCH,
    Slot,
    forge_answering,
    git,
    push_jobs,
    pushes_of,
    record_checkout,
    stand_no_worker_up,
    stranded,
)
from tests.teatree_started_tickets.test_started_tickets import _OVERLAY, _outcome_of, _started

KILLED = "claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)"
_JOB = ".push_interrupted_work"


def _branch_pushes(job: DBTaskResult) -> list[dict[str, object]]:
    return [push for push in job.return_value["pushes"] if push["branch"] == BRANCH]


def _queued_branches() -> list[str]:
    return [request["branch"] for job in push_jobs(_JOB) for request in job.args_kwargs["args"][1]]


def _pushed_branches(pushed: Mock) -> list[str]:
    return [call.kwargs["branch"].name for call in pushed.call_args_list]


def _killed_run(ticket: Ticket) -> Task:
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
    )
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=KILLED)
    return task


def _landed(sha: str) -> PushOutcome:
    return PushOutcome(
        ok=True, branch=BRANCH, remote="origin", credential_source=CredentialSource.OVERLAY_ROUTE, pushed_sha=sha
    )


class TestTheWorkOfAKilledRunIsPushed(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _ticket(self, number: int, state: str = Ticket.State.PLAN_RECORDED) -> Ticket:
        return stranded(self.slot, number, state)

    def test_the_committed_tip_is_queued_and_pushed_to_the_factory_branch_without_force(self) -> None:
        ticket = self._ticket(1950)

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)
        with patch.object(push_job, "push_branch", return_value=_landed(self.slot.local_head)) as pushed:
            drain_ready_batch(max_jobs=10)

        [job] = push_jobs(_JOB)
        [push] = _branch_pushes(job)
        assert (push["branch"], push["sha"], push["landed"]) == (BRANCH, self.slot.local_head, True)
        pushed.assert_any_call(
            repo=str(self.slot.path),
            branch=BranchRef(BRANCH).pinned(self.slot.local_head),
            replaces="",
            ship_opens_pr=True,
            gates_waived=False,
        )
        assert _pushed_branches(pushed).count(BRANCH) == 1

    def test_the_real_push_carries_the_commits_and_never_an_uncommitted_file(self) -> None:
        ticket = self._ticket(1951)
        (self.slot.path / "draft.txt").write_text("not committed\n")

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        assert self.slot.origin_head == self.slot.local_head
        assert "draft.txt" not in git("ls-tree", "-r", "--name-only", BRANCH, cwd=self.slot.origin)
        assert (self.slot.path / "draft.txt").exists()

    def test_a_branch_that_moved_after_the_queue_is_refused_and_reported(self) -> None:
        ticket = self._ticket(1952)
        keep_interrupted_work(_killed_run(ticket), after_attempt=0)
        self.slot.commit("later.txt")

        with patch.object(push_job, "push_branch") as pushed:
            drain_ready_batch(max_jobs=10)

        [push] = _branch_pushes(push_jobs(_JOB)[0])
        assert push["landed"] is False
        assert "moved since its tip was read" in push["detail"]
        assert BRANCH not in _pushed_branches(pushed)

    def test_a_checkout_a_run_holds_again_when_the_job_runs_is_not_pushed_under_it(self) -> None:
        ticket = self._ticket(1957)
        keep_interrupted_work(_killed_run(ticket), after_attempt=0)
        acquire(Worktree.objects.get(ticket=ticket), holder="task:9999", holder_session="the-next-run")

        with patch.object(push_job, "push_branch") as pushed:
            drain_ready_batch(max_jobs=10)

        [push] = _branch_pushes(push_jobs(_JOB)[0])
        assert push["landed"] is False
        assert "a run holds the checkout again" in push["detail"]
        assert BRANCH not in _pushed_branches(pushed)

    def test_a_tip_its_remote_tracking_ref_already_names_queues_nothing(self) -> None:
        ticket = self._ticket(1958)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)

        assert push_jobs(_JOB) == []

    def test_a_tip_the_remote_holds_queues_nothing_though_the_tracking_ref_lags(self) -> None:
        ticket = self._ticket(1953)
        git("push", "-q", str(self.slot.origin), BRANCH, cwd=self.slot.path)

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)

        assert push_jobs(_JOB) == []

    def test_a_second_interruption_while_the_push_waits_queues_nothing_more(self) -> None:
        ticket = self._ticket(1954)

        first = _killed_run(ticket)
        keep_interrupted_work(first, after_attempt=0)
        Task.objects.filter(pk=first.pk).update(status=Task.Status.FAILED)
        keep_interrupted_work(_killed_run(ticket), after_attempt=0)

        assert len(push_jobs(_JOB)) == 1

    def test_the_sweep_waits_on_the_queued_push_and_queues_no_second_one_for_the_same_reservation(self) -> None:
        ticket = self._ticket(1955, state=Ticket.State.CODED)
        task = _killed_run(ticket)
        keep_interrupted_work(task, after_attempt=0)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)

        outcome = _outcome_of(ticket)

        assert outcome.kind == "waiting"
        assert not push_jobs()

    def test_a_kill_while_the_drain_push_waits_queues_nothing(self) -> None:
        ticket = self._ticket(1956, state=Ticket.State.CODED)
        _outcome_of(ticket)
        assert len(push_jobs()) == 1

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)

        assert push_jobs(_JOB) == []

    def test_a_run_that_ended_on_its_own_publishes_its_branch(self) -> None:
        ticket = _started(1964, state=Ticket.State.CODED)
        record_checkout(ticket, self.slot)
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="reviewing"), phase="reviewing"
        )
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, error="")

        keep_interrupted_work(task, after_attempt=0)

        assert BRANCH in _queued_branches()


class TestWhatIsNeverPushed(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def test_a_branch_that_is_not_a_factory_branch_is_queued_under_the_tickets_factory_name(self) -> None:
        ticket = _started(1961, state=Ticket.State.CODED)
        git("checkout", "-q", "-b", "feature/not-the-factory", cwd=self.slot.path)
        Worktree.objects.create(
            ticket=ticket,
            overlay=_OVERLAY,
            repo_path="example-product",
            branch="feature/not-the-factory",
            extra={"worktree_path": str(self.slot.path)},
        )

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)

        with forge_answering(""):
            drain_ready_batch(max_jobs=10)

        renamed = Worktree.objects.get(ticket=ticket).branch
        assert renamed.startswith("factory/1961-")
        assert renamed in [push["branch"] for job in push_jobs(_JOB) for push in pushes_of(job) if push["landed"]]

    def test_a_checkout_that_left_its_branch_is_never_queued(self) -> None:
        ticket = _started(1962, state=Ticket.State.CODED)
        record_checkout(ticket, self.slot)
        git("checkout", "-q", "-b", "factory/somewhere-else", cwd=self.slot.path)

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)

        assert push_jobs(_JOB) == []

    def test_a_ticket_under_review_keeps_its_merge_request_head(self) -> None:
        ticket = _started(1963, state=Ticket.State.PR_OPENED)
        record_checkout(ticket, self.slot)

        keep_interrupted_work(_killed_run(ticket), after_attempt=0)

        assert BRANCH not in _queued_branches()
