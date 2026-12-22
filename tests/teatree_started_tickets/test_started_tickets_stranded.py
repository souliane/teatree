"""Finished commits a slot left unpushed are queued by the sweep, pushed by the worker and recovered from its record."""

import contextlib
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.landing_verification import e2e_spec_unexecuted_error
from teatree.cleanup_proof import live_remote
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models import PullRequest, Session, Task, Ticket, UnshippedWorkRecord, Worktree
from teatree.started_tickets import drain, intake, merge_request_heads, push_job, report, shipping_hold
from teatree.started_tickets.stranded import Checkout
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Context, classify
from tests._stranded_fixtures import (
    BRANCH,
    OpenMergeRequest,
    Slot,
    e2e_task,
    git,
    push_jobs,
    pushes_of,
    record_checkout,
    record_green_e2e_run,
    record_open_merge_request,
    run_worker,
    served_per_repo,
    stand_no_worker_up,
    stopped_for_input,
    stranded,
)
from tests.teatree_started_tickets.test_started_tickets import (
    _OVERLAY,
    _failed,
    _outcome_of,
    _owner_questions,
    _started,
)


def _dry_run_action(ticket: Ticket) -> str:
    [outcome] = [o for o in sweep(dry_run=True) if o.ticket == ticket.pk]
    return outcome.action


class TestStrandedWorkIsDrained(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _published_and_untouched(self, number: int, state: str) -> None:
        ticket = stranded(self.slot, number, state)

        _outcome_of(ticket)
        run_worker()

        ticket.refresh_from_db()
        assert self.slot.origin_head == self.slot.local_head
        assert ticket.state == state
        assert "reopened_from" not in ticket.extra
        assert not PullRequest.objects.filter(ticket=ticket).exists()  # the push opens none
        assert not ticket.tasks.filter(phase__in=[*phase_spellings("shipping"), *phase_spellings("reviewing")]).exists()

    def test_a_review_requested_ticket_is_queued_pushed_by_the_worker_and_reopened_from_the_recorded_outcome(
        self,
    ) -> None:
        ticket = stranded(self.slot, 801, Ticket.State.REVIEW_REQUESTED)

        queued = _outcome_of(ticket)
        assert (queued.kind, queued.action.startswith("queued")) == ("stranded", True)
        assert self.slot.origin_head != self.slot.local_head
        [job] = push_jobs()
        assert job.status == "READY"

        run_worker()
        job.refresh_from_db()
        ticket.refresh_from_db()
        assert self.slot.origin_head == self.slot.local_head
        assert pushes_of(job)[0]["pushed_sha"] == self.slot.local_head
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        ticket.transitions.create(from_state=ticket.state, to_state=ticket.state, triggered_by="observation")
        assert _dry_run_action(ticket) == "would reopen the ticket: its branch is pushed"

        applied = _outcome_of(ticket)
        ticket.refresh_from_db()
        assert "reopened" in applied.action
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert ticket.extra["reopened_from"] == Ticket.State.REVIEW_REQUESTED
        assert not ticket.tasks.filter(phase="planning").exists()

    def test_a_coded_ticket_is_published_and_stays_coded(self) -> None:
        self._published_and_untouched(802, Ticket.State.CODED)

    def test_a_tested_ticket_is_published_and_stays_tested(self) -> None:
        self._published_and_untouched(817, Ticket.State.TESTED)

    def test_a_review_requested_after_the_push_keeps_its_progress(self) -> None:
        ticket = stranded(self.slot, 850, Ticket.State.PR_OPENED)
        _outcome_of(ticket)
        run_worker()
        ticket.refresh_from_db()
        ticket.request_review()
        ticket.save()

        assert "would reopen" not in _dry_run_action(ticket)
        _outcome_of(ticket)
        ticket.refresh_from_db()
        assert (ticket.state, len(push_jobs())) == (Ticket.State.REVIEW_REQUESTED, 1)
        assert "reopened_from" not in ticket.extra

    def test_review_progress_after_a_push_is_selected_survives_its_application(self) -> None:
        ticket = stranded(self.slot, 851, Ticket.State.PR_OPENED)
        _outcome_of(ticket)
        run_worker()
        ticket.refresh_from_db()
        selected = classify(ticket, Context.build())
        assert selected is not None and selected.push is not None
        current = Ticket.objects.get(pk=ticket.pk)
        current.request_review()
        current.save()

        drain.run(selected)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert "reopened_from" not in ticket.extra

    def test_a_second_tick_after_the_push_drains_nothing_and_reopens_nothing_twice(self) -> None:
        ticket = stranded(self.slot, 803, Ticket.State.REVIEW_REQUESTED)
        _outcome_of(ticket)
        run_worker()
        _outcome_of(ticket)
        pushed = self.slot.origin_head

        later = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert later.kind != "stranded"
        assert (self.slot.origin_head, len(push_jobs()), ticket.state) == (pushed, 1, Ticket.State.PLAN_RECORDED)

    def test_a_running_task_keeps_its_ticket_untouched(self) -> None:
        ticket = stranded(self.slot, 804, Ticket.State.CODED)
        session = Session.objects.create(ticket=ticket, agent_id="testing")
        Task.objects.create(ticket=ticket, session=session, phase="testing", status=Task.Status.CLAIMED)

        outcome = _outcome_of(ticket)

        assert outcome.kind == "busy"
        assert (push_jobs(), self.slot.origin_head != self.slot.local_head) == ([], True)

    def test_a_ticket_whose_coding_attempt_failed_is_left_to_its_retry(self) -> None:
        ticket = stranded(self.slot, 805, Ticket.State.PLAN_RECORDED)
        _failed(ticket, "coding")

        outcome = _outcome_of(ticket)

        assert outcome.kind != "stranded"
        assert (push_jobs(), self.slot.origin_head != self.slot.local_head) == ([], True)

    def test_a_coding_attempt_that_stopped_for_input_is_published_in_place(self) -> None:
        ticket = stranded(self.slot, 813, Ticket.State.PLAN_RECORDED)
        stopped_for_input(ticket, card_dismissed=True)

        queued = _outcome_of(ticket)
        run_worker()

        ticket.refresh_from_db()
        assert queued.kind == "stranded"
        assert self.slot.origin_head == self.slot.local_head
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert "reopened_from" not in ticket.extra
        assert not PullRequest.objects.filter(ticket=ticket).exists()  # the push opens none
        assert ticket.tasks.count() == 1

    def test_a_coding_attempt_that_stopped_for_input_is_published_while_its_owner_card_is_pending(self) -> None:
        ticket = stranded(self.slot, 818, Ticket.State.PLAN_RECORDED)
        card = stopped_for_input(ticket, card_dismissed=False)

        queued = _outcome_of(ticket)
        run_worker()
        later = _outcome_of(ticket)

        ticket.refresh_from_db()
        card.refresh_from_db()
        assert queued.kind == "stranded"
        assert self.slot.origin_head == self.slot.local_head
        assert (card.answered_at, card.dismissed_at) == (None, None)
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert "reopened_from" not in ticket.extra
        assert ticket.tasks.count() == 1
        assert (later.kind, f"owner question #{card.pk} pending" in later.reason, len(push_jobs())) == (
            "waiting",
            True,
            1,
        )

    def test_a_remote_that_cannot_be_read_drains_nothing(self) -> None:
        ticket = stranded(self.slot, 811, Ticket.State.CODED)
        git("remote", "set-url", "origin", str(self.root / "gone.git"), cwd=self.slot.path)

        outcome = _outcome_of(ticket)

        assert outcome.kind == "unreadable"
        assert "gone.git" in outcome.reason
        assert (push_jobs(), self.slot.origin_head != self.slot.local_head) == ([], True)

    def test_a_checkout_git_cannot_read_never_breaks_the_ticket(self) -> None:
        ticket = stranded(self.slot, 812, Ticket.State.CODED)
        shutil.rmtree(self.slot.path / ".git")

        assert _outcome_of(ticket).kind == "idle"

    def test_a_comparison_git_cannot_finish_drains_nothing(self) -> None:
        ticket = stranded(self.slot, 821, Ticket.State.CODED)

        with patch.object(live_remote, "commits_on_no_live_ref", side_effect=OSError("git went away")):
            outcome = _outcome_of(ticket)

        assert outcome.kind == "unreadable"
        assert (push_jobs(), self.slot.origin_head != self.slot.local_head) == ([], True)

    def test_a_worktree_row_with_no_path_never_reads_the_working_directory(self) -> None:
        ticket = _started(822, state=Ticket.State.CODED)
        Worktree.objects.create(ticket=ticket, overlay=_OVERLAY, repo_path="example-product", branch=BRANCH)

        with contextlib.chdir(self.slot.path):
            outcome = _outcome_of(ticket)

        assert outcome.kind != "stranded"
        assert push_jobs() == []

    def test_a_refused_push_is_recorded_for_automatic_recovery_and_does_not_reopen(self) -> None:
        ticket = stranded(self.slot, 806, Ticket.State.REVIEW_REQUESTED)
        self.slot.diverge_origin(self.root, name="work.txt")
        _outcome_of(ticket)
        run_worker()
        assert _dry_run_action(ticket).startswith("would recover automatically: the push failed")

        asked = _outcome_of(ticket)
        silent = _outcome_of(ticket)

        ticket.refresh_from_db()
        [push] = pushes_of(push_jobs()[0])
        assert "cooling down" in asked.action
        assert push["detail"] in ticket.extra["factory_operational_recovery"]["push"]["failure"]
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert (len(_owner_questions()), len(push_jobs()), silent.action.startswith("queued")) == (0, 1, False)
        assert (silent.kind, BRANCH in silent.reason, self.slot.local_head[:8] in silent.reason) == (
            "stranded",
            True,
            True,
        )

    def test_a_dry_run_says_it_would_queue_the_push_and_queues_nothing(self) -> None:
        ticket = stranded(self.slot, 808, Ticket.State.REVIEW_REQUESTED)

        action = _dry_run_action(ticket)

        ticket.refresh_from_db()
        assert action.startswith("would queue")
        assert (push_jobs(), self.slot.origin_head != self.slot.local_head) == ([], True)
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_stranded_work_is_named_in_the_report_and_holds_only_its_own_overlays_intake(self) -> None:
        ticket = stranded(self.slot, 809, Ticket.State.CODED)

        assert report.idle_summary().tickets == (f"{shipping_hold.ticket_name(ticket)} (unpushed work)",)
        assert intake.assess("t3-teatree", 3).moves_on_first == (ticket.issue_url,)
        assert intake.started_work_holds_intake("another-overlay", 3) == ""


class TestTheDrainReadsTheRemoteItself(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def test_a_branch_deleted_on_the_remote_is_republished_though_the_local_tracking_ref_says_it_is_there(self) -> None:
        ticket = stranded(self.slot, 814, Ticket.State.CODED, captured=True)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        self.slot.delete_origin_branch_from_a_second_clone(self.root)
        assert git("rev-parse", f"origin/{BRANCH}", cwd=self.slot.path) == self.slot.local_head

        queued = _outcome_of(ticket)
        run_worker()

        assert queued.kind == "stranded"
        assert self.slot.origin_head == self.slot.local_head


class TestTheDrainOwnsOneRefAndOneCommit(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _drifted(self, number: int, drift: tuple[str, ...], cause: str, cause_words: str) -> None:
        ticket = stranded(self.slot, number, Ticket.State.CODED, captured=True)
        git(*drift, cwd=self.slot.path)
        assert _dry_run_action(ticket).startswith(f"would recover automatically: the checkout {cause_words}")

        outcome = _outcome_of(ticket)
        run_worker()

        assert "cooling down" in outcome.action
        ticket.refresh_from_db()
        assert cause in ticket.extra["factory_operational_recovery"]["checkout"]["failure"]
        assert _owner_questions() == []
        assert UnshippedWorkRecord.objects.filter(checkout_path=str(self.slot.path)).count() == 1
        assert (push_jobs(), self.slot.origin_head != self.slot.local_head) == ([], True)

    def test_a_checkout_on_another_branch_pushes_nothing_and_names_the_branch_it_is_on(self) -> None:
        self._drifted(815, ("checkout", "-q", "-b", "scratch"), "scratch", "is on branch scratch")

    def test_a_detached_checkout_pushes_nothing_and_says_it_is_detached(self) -> None:
        self._drifted(820, ("checkout", "-q", "--detach"), "detached", "has a detached HEAD")

    def test_commits_another_branch_holds_in_the_checkout_are_not_the_tickets_unpushed_work(self) -> None:
        ticket = stranded(self.slot, 816, Ticket.State.CODED, captured=True)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        git("checkout", "-q", "-b", "scratch", cwd=self.slot.path)
        self.slot.commit("scratch.txt")

        outcome = _outcome_of(ticket)

        assert outcome.kind != "stranded"
        assert push_jobs() == []

    def test_a_branch_that_moved_after_it_was_queued_is_not_pushed_and_the_record_says_why(self) -> None:
        ticket = stranded(self.slot, 819, Ticket.State.CODED)
        _outcome_of(ticket)
        self.slot.commit("later.txt")

        run_worker()

        [job] = push_jobs()
        [push] = pushes_of(job)
        assert self.slot.origin_head != self.slot.local_head
        assert (push["landed"], "moved" in push["detail"]) == (False, True)


@pytest.mark.usefixtures("self_reviewed_ship_head")
class TestAPushTheOpenMergeRequestAlreadyCarries(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _landed(self, number: int) -> Ticket:
        """A ticket in review with a live merge request, its stranded commit pushed by the worker and not yet acted on."""
        ticket = stranded(self.slot, number, Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(ticket)
        _outcome_of(ticket)
        run_worker()
        assert self.slot.origin_head == self.slot.local_head
        return ticket

    def _stays_in_review_with_the_job_done(self, ticket: Ticket) -> None:
        ticket.refresh_from_db()
        assert (ticket.state, "reopened_from" in ticket.extra) == (Ticket.State.REVIEW_REQUESTED, False)
        assert push_job.acted_on(ticket) == str(push_jobs()[0].id)

    def test_the_job_is_marked_done_and_the_ticket_stays_in_review_when_the_merge_request_head_is_the_pushed_commit(
        self,
    ) -> None:
        ticket = self._landed(901)
        [job] = push_jobs()
        merge_request = OpenMergeRequest(self.slot.local_head)

        with merge_request.served():
            would = _dry_run_action(ticket)
            applied = _outcome_of(ticket)
            self._stays_in_review_with_the_job_done(ticket)
            settled = dict(ticket.extra)
            _outcome_of(ticket)

        ticket.refresh_from_db()
        sha = self.slot.local_head[:8]
        assert would == f"would mark job {str(job.id)[:8]} done: the open merge request already carries {sha}"
        assert (f"job {str(job.id)[:8]}" in applied.action, sha in applied.action) == (True, True)
        assert (ticket.state, ticket.extra) == (Ticket.State.REVIEW_REQUESTED, settled)

    def test_a_commit_a_second_route_pushed_after_the_job_was_queued_lands_the_job_and_reopens_nothing(self) -> None:
        ticket = stranded(self.slot, 906, Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(ticket)
        _outcome_of(ticket)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        run_worker()
        with OpenMergeRequest(self.slot.local_head).served():
            _outcome_of(ticket)
            self._stays_in_review_with_the_job_done(ticket)
            settled = dict(ticket.extra)
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert (ticket.state, ticket.extra) == (Ticket.State.REVIEW_REQUESTED, settled)

    def test_an_e2e_commit_judged_at_its_local_head_is_pushed_by_the_drain_and_carried_without_a_reopen(self) -> None:
        ticket = stranded(self.slot, 907, Ticket.State.REVIEW_REQUESTED)
        record_open_merge_request(ticket)
        e2e = e2e_task(ticket, ended=True)
        record_green_e2e_run(ticket, self.slot.local_head)
        assert e2e_spec_unexecuted_error(e2e, phase="e2e") == ""

        _outcome_of(ticket)
        run_worker()
        with OpenMergeRequest(self.slot.local_head).served():
            _outcome_of(ticket)

        assert self.slot.origin_head == self.slot.local_head
        self._stays_in_review_with_the_job_done(ticket)

    def test_a_commit_pushed_on_top_of_the_landed_one_is_carried_too(self) -> None:
        ticket = self._landed(902)
        landed_sha = self.slot.local_head
        self.slot.commit("later.txt")
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        assert self.slot.local_head != landed_sha

        with OpenMergeRequest(self.slot.local_head).served():
            _outcome_of(ticket)

        self._stays_in_review_with_the_job_done(ticket)

    def test_a_merge_request_head_that_does_not_descend_from_the_pushed_commit_still_reopens_the_ticket(self) -> None:
        ticket = self._landed(903)
        elsewhere = git("commit-tree", f"{BRANCH}^{{tree}}", "-m", "elsewhere", cwd=self.slot.path)

        with OpenMergeRequest(elsewhere).served():
            would = _dry_run_action(ticket)
            applied = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert would == "would reopen the ticket: its branch is pushed"
        assert ("reopened" in applied.action, elsewhere[:8] in applied.action) == (True, True)
        assert (ticket.state, ticket.extra["reopened_from"]) == (
            Ticket.State.PLAN_RECORDED,
            Ticket.State.REVIEW_REQUESTED,
        )

    def test_a_merge_request_head_nobody_could_read_reopens_nothing_until_it_can_be_read(self) -> None:
        ticket = self._landed(904)

        with OpenMergeRequest().served():
            would = _dry_run_action(ticket)
            blind = _outcome_of(ticket)
        ticket.refresh_from_db()
        assert would.startswith("would read the open merge request again:")
        assert blind.action.startswith("none:")
        assert "could not be read" in blind.action
        assert (ticket.state, "reopened_from" in ticket.extra, push_job.acted_on(ticket)) == (
            Ticket.State.REVIEW_REQUESTED,
            False,
            "",
        )

        with OpenMergeRequest(self.slot.local_head).served():
            _outcome_of(ticket)
        self._stays_in_review_with_the_job_done(ticket)

    def test_a_live_merge_request_row_whose_url_names_no_merge_request_is_logged_and_the_ticket_reopens(self) -> None:
        url = "https://example.invalid/not-a-merge-request"
        ticket = stranded(self.slot, 908, Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=ticket, overlay=_OVERLAY, url=url, repo="example-group/example-product")
        _outcome_of(ticket)
        run_worker()

        with self.assertLogs(merge_request_heads.logger, "WARNING") as logged:
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert url in logged.output[0]

    def test_a_closed_merge_request_row_is_never_read_so_a_head_it_names_carries_nothing(self) -> None:
        ticket = self._landed(909)
        ticket.pull_requests.update(state=PullRequest.State.CLOSED)

        with OpenMergeRequest(self.slot.local_head).served() as forge:
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert (ticket.state, forge.reads) == (Ticket.State.PLAN_RECORDED, 0)

    def test_a_second_merge_request_nobody_can_read_does_not_hold_a_push_the_first_one_carries(self) -> None:
        ticket = self._landed(910)
        record_open_merge_request(ticket, repo="example-client", iid=7871)
        answers = {
            "example-group/example-product": OpenMergeRequest(self.slot.local_head),
            "example-group/example-client": OpenMergeRequest(),
        }

        with served_per_repo(answers):
            _outcome_of(ticket)

        self._stays_in_review_with_the_job_done(ticket)

    def test_every_push_of_a_ticket_with_two_checkouts_must_be_carried_or_the_ticket_reopens(self) -> None:
        second = Slot.build(self.root, repo="example-client")
        second.commit("second.txt")
        ticket = stranded(self.slot, 905, Ticket.State.REVIEW_REQUESTED)
        record_checkout(ticket, second, repo="example-client")
        record_open_merge_request(ticket)
        record_open_merge_request(ticket, repo="example-client", iid=7871)
        _outcome_of(ticket)
        run_worker()
        assert (self.slot.origin_head, second.origin_head) == (self.slot.local_head, second.local_head)

        with OpenMergeRequest(self.slot.local_head).served():
            _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED


def test_the_git_helper_ignores_the_environment_a_hook_exports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    decoy = tmp_path / "decoy"
    git("init", "-q", str(decoy), cwd=tmp_path)
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(decoy / ".git" / "index"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))

    slot = Slot.build(tmp_path)

    assert slot.origin_head != slot.local_head
    assert git("for-each-ref", cwd=decoy) == ""
    assert not (decoy / "work.txt").exists()


def test_a_worktree_row_with_a_path_and_no_branch_is_not_a_checkout() -> None:
    assert Checkout.from_row(Worktree(extra={"worktree_path": "/work/example-product"}, branch="")) is None
