"""On an open merge request, the push closes a coding, testing or debugging run and the next phase waits for it."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agents.interrupted_work import keep_interrupted_work
from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.worktree_occupancy import acquire, task_holder_id
from teatree.forge_client.forge_merged_lookup import MergedRead
from teatree.loop.queue_drain import drain_ready_batch
from teatree.started_tickets import push_job
from teatree.started_tickets.factory_branch import factory_branch_name
from tests._merge_chain_fixtures import planned_ticket
from tests._stranded_fixtures import BRANCH, Slot, forge_answering, git, stand_no_worker_up, stranded

_JOB = ".push_interrupted_work"


def _finished(ticket: Ticket, phase: str) -> Task:
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id=phase),
        phase=phase,
        status=Task.Status.COMPLETED,
    )
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, result={})
    return task


class TestTheClosingStepPushesAFinishedRun(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _ticket(self, number: int, state: str) -> Ticket:
        return stranded(self.slot, number, state)

    def test_a_finished_run_pushes_its_commits_while_it_still_holds_the_checkout(self) -> None:
        checkouts: list[Slot] = []
        for number, (phase, state) in enumerate(
            [
                ("coding", Ticket.State.PLAN_RECORDED),
                ("testing", Ticket.State.CODED),
                ("debugging", Ticket.State.CODED),
            ],
            start=1960,
        ):
            root = self.root / phase
            root.mkdir()
            checkout = Slot.build(root)
            checkout.commit(f"{phase}.txt")
            assert checkout.origin_head != checkout.local_head
            checkouts.append(checkout)
            ticket = stranded(checkout, number, state)
            task = _finished(ticket, phase)
            acquire(Worktree.objects.get(ticket=ticket), holder=task_holder_id(task), holder_session="its-own-run")
            keep_interrupted_work(task, after_attempt=0)

        jobs = DBTaskResult.objects.filter(task_path__endswith=_JOB)
        assert jobs.count() == 3
        drain_ready_batch(max_jobs=10)

        assert [checkout.origin_head for checkout in checkouts] == [checkout.local_head for checkout in checkouts]
        receipts = sorted(
            (push["path"], push["branch"], push["sha"], push["pushed_sha"], push["landed"])
            for job in jobs
            for push in job.return_value["pushes"]
            if push["branch"] == BRANCH
        )
        assert receipts == sorted(
            (str(checkout.path), BRANCH, checkout.local_head, checkout.local_head, True) for checkout in checkouts
        )

    def test_the_phase_the_unpublished_work_held_back_is_minted_once_the_push_has_landed(self) -> None:
        ticket = self._ticket(1964, Ticket.State.CODED)
        ticket.merge_extra(set_keys={"unpublished_checkout": "1 commit(s) of the branch are on no remote"})

        keep_interrupted_work(_finished(ticket, "coding"), after_attempt=0)
        assert not ticket.tasks.filter(phase="testing").exists()
        drain_ready_batch(max_jobs=10)

        assert ticket.tasks.filter(phase="testing").exists()
        assert "unpublished_checkout" not in Ticket.objects.get(pk=ticket.pk).extra

    def test_a_push_that_landed_nothing_mints_nothing(self) -> None:
        ticket = self._ticket(1965, Ticket.State.CODED)
        ticket.merge_extra(set_keys={"unpublished_checkout": "1 commit(s) of the branch are on no remote"})

        keep_interrupted_work(_finished(ticket, "coding"), after_attempt=0)
        with patch.object(push_job, "push_branch", side_effect=OSError("no network")):
            drain_ready_batch(max_jobs=10)

        assert not ticket.tasks.filter(phase="testing").exists()

    def test_a_branch_with_an_older_name_is_pushed_as_a_factory_branch_and_recorded_on_the_ticket(self) -> None:
        ticket = self._ticket(14, Ticket.State.CODED)
        git("checkout", "-q", "-b", "12-improve-export", cwd=self.slot.path)
        self.slot.commit("finished.txt")
        Worktree.objects.filter(ticket=ticket).update(branch="12-improve-export")
        ticket.merge_extra(set_keys={"unpublished_checkout": "1 commit(s) of the branch are on no remote"})

        keep_interrupted_work(_finished(ticket, "coding"), after_attempt=0)
        with forge_answering(""):
            drain_ready_batch(max_jobs=10)

        renamed = factory_branch_name(ticket_number=ticket.issue_number, description=ticket.short_description)
        assert Worktree.objects.get(ticket=ticket).branch == renamed
        assert git("rev-parse", renamed, cwd=self.slot.origin) == git("rev-parse", "HEAD", cwd=self.slot.path)
        assert ticket.tasks.filter(phase="testing").exists()

    def test_a_remote_branch_that_moved_is_merged_once_and_the_push_retried(self) -> None:
        ticket = self._ticket(1967, Ticket.State.CODED)
        self.slot.diverge_origin(self.slot.path.parent.parent)
        ticket.merge_extra(set_keys={"unpublished_checkout": "1 commit(s) of the branch are on no remote"})

        keep_interrupted_work(_finished(ticket, "coding"), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        assert self.slot.origin_head == self.slot.local_head
        assert {"finished work.txt", "someone else"} <= set(
            git("log", "--format=%s", BRANCH, cwd=self.slot.origin).split("\n")
        )
        assert ticket.tasks.filter(phase="testing").exists()

    def test_the_review_is_held_until_the_finished_testing_work_is_on_the_remote(self) -> None:
        ticket = self._ticket(1968, Ticket.State.TESTED)
        ticket.merge_extra(set_keys={"unpublished_checkout": "1 commit(s) of the branch are on no remote"})

        keep_interrupted_work(_finished(ticket, "testing"), after_attempt=0)
        assert not ticket.tasks.filter(phase="reviewing").exists()
        assert self.slot.origin_head != self.slot.local_head
        drain_ready_batch(max_jobs=10)

        assert self.slot.origin_head == self.slot.local_head
        assert "unpublished_checkout" not in Ticket.objects.get(pk=ticket.pk).extra

    def test_the_sweeps_push_of_an_older_branch_name_lands_under_the_factory_name(self) -> None:
        ticket = self._ticket(1969, Ticket.State.REVIEW_REQUESTED)
        git("branch", "-m", BRANCH, "12-improve-export", cwd=self.slot.path)
        Worktree.objects.filter(ticket=ticket).update(branch="12-improve-export")
        head = git("rev-parse", "HEAD", cwd=self.slot.path)
        request = push_job.Request(path=str(self.slot.path), branch="12-improve-export", sha=head)

        with forge_answering(""):
            [pushed] = push_job.push_now(ticket.pk, [request])["pushes"]

        renamed = factory_branch_name(ticket_number=ticket.issue_number, description=ticket.short_description)
        assert (pushed["landed"], pushed["branch"]) == (True, renamed)
        assert git("rev-parse", renamed, cwd=self.slot.origin) == head
        assert Worktree.objects.get(ticket=ticket).branch == renamed

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_a_branch_whose_merge_request_is_open_is_pushed_under_its_own_name(self) -> None:
        ticket = self._ticket(1970, Ticket.State.REVIEW_REQUESTED)
        old = "12-smoke-box"
        git("branch", "-m", BRANCH, old, cwd=self.slot.path)
        Worktree.objects.filter(ticket=ticket).update(branch=old)
        record_pr_url(ticket, "https://gitlab.com/example-group/example-factory/-/merge_requests/970", old)
        head = git("rev-parse", "HEAD", cwd=self.slot.path)

        with patch("teatree.forge_client.forge_merged_lookup.read_merged_request", return_value=MergedRead()):
            [pushed] = push_job.push_now(ticket.pk, [push_job.Request(path=str(self.slot.path), branch=old, sha=head)])[
                "pushes"
            ]

        assert (pushed["landed"], pushed["branch"]) == (True, old)
        assert git("rev-parse", old, cwd=self.slot.origin) == head
        assert Worktree.objects.get(ticket=ticket).branch == old

    def _carried(self, number: int, old: str) -> tuple[Ticket, push_job.Request]:
        ticket = self._ticket(number, Ticket.State.REVIEW_REQUESTED)
        git("branch", "-m", BRANCH, old, cwd=self.slot.path)
        Worktree.objects.filter(ticket=ticket).update(branch=old)
        head = git("rev-parse", "HEAD", cwd=self.slot.path)
        return ticket, push_job.Request(path=str(self.slot.path), branch=old, sha=head)

    def test_an_older_name_waits_while_the_forge_cannot_say_whose_merge_request_it_carries(self) -> None:
        ticket, request = self._carried(1973, "carried-change")
        remote_before = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.slot.origin)

        with forge_answering(None):
            [pushed] = push_job.push_now(ticket.pk, [request])["pushes"]

        assert (pushed["landed"], pushed["branch"]) == (False, "carried-change")
        assert "carried-change" in pushed["detail"]
        assert git("branch", "--show-current", cwd=self.slot.path) == "carried-change"
        assert Worktree.objects.get(ticket=ticket).branch == "carried-change"
        assert git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.slot.origin) == remote_before

    def test_a_colleagues_open_merge_request_on_an_older_name_is_left_alone(self) -> None:
        ticket, request = self._carried(1974, "carried-change")
        theirs = git("rev-parse", "HEAD~1", cwd=self.slot.path)
        git("push", "-q", "origin", f"{theirs}:refs/heads/carried-change", cwd=self.slot.path)
        url = "https://gitlab.com/example-group/example-product/-/merge_requests/971"

        with forge_answering(url, author="a-colleague"):
            [pushed] = push_job.push_now(ticket.pk, [request])["pushes"]

        renamed = factory_branch_name(ticket_number=ticket.issue_number, description=ticket.short_description)
        assert (pushed["landed"], pushed["branch"]) == (True, renamed)
        assert git("rev-parse", renamed, cwd=self.slot.origin) == request["sha"]
        assert git("rev-parse", "carried-change", cwd=self.slot.origin) == theirs

    def test_a_finished_review_publishes_what_its_checkout_holds_like_any_other_run(self) -> None:
        ticket = self._ticket(1963, Ticket.State.TESTED)

        keep_interrupted_work(_finished(ticket, "reviewing"), after_attempt=0)

        queued = DBTaskResult.objects.filter(task_path__endswith=_JOB)
        assert BRANCH in [request["branch"] for job in queued for request in job.args_kwargs["args"][1]]


@pytest.mark.django_db
class TestNoNextPhaseMintsOverUnpublishedWork:
    @staticmethod
    def _coding(result: dict[str, object]) -> Task:
        ticket = planned_ticket(Ticket.State.PLAN_RECORDED)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="coder"),
            phase="coding",
            status=Task.Status.COMPLETED,
        )
        TaskAttempt.objects.create(task=task, exit_code=0, result=result)
        return task

    def test_a_coding_run_whose_commits_no_remote_has_mints_no_testing_task(self) -> None:
        task = self._coding({"unpublished_checkout": "1 commit(s) of factory/1-x are on no remote"})

        assert task._apply_phase_transition() is True

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED
        assert not Task.objects.filter(ticket=task.ticket, phase="testing").exists()

    def test_a_published_coding_run_mints_the_testing_task(self) -> None:
        task = self._coding({})

        assert task._apply_phase_transition() is True

        assert Task.objects.filter(ticket=task.ticket, phase="testing").exists()
