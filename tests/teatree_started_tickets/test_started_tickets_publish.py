"""An e2e run's own commits are pushed through the worker's push seam, and the merge request head is read back."""

from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django_tasks_db.models import DBTaskResult

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.landing_verification import E2E_SPEC_UNEXECUTED_ERROR, e2e_spec_unexecuted_error
from teatree.cleanup_proof import live_remote
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.review.self_review_note import MARKER_PREFIX, publish_self_review_notes
from teatree.started_tickets import publish, push_job
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from tests._approval_fakes import no_head_is_held
from tests._send_gate import allow_forge_repos
from tests._stranded_fixtures import (
    BRANCH,
    OpenMergeRequest,
    Slot,
    e2e_task,
    git,
    push_jobs,
    record_checkout,
    record_green_e2e_run,
    record_open_merge_request,
    stranded,
)
from tests.factories import waive_rubric
from tests.teatree_agents.test_review_envelope_recorder import _envelope
from tests.teatree_core.review.test_self_review_note import _Forge as _NoteForge
from tests.teatree_started_tickets.test_started_tickets_unreadable import FlakyRemote

_SLUG = "example-group/example-product"


@pytest.mark.usefixtures("self_reviewed_ship_head")
class TestPublishingAnE2eRunsCommits(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(publish, "READ_BACK_PAUSE_SECONDS", 0.0)
        monkeypatch.delenv(RUN_TASK_ENV, raising=False)

    def setUp(self) -> None:
        self.ticket = stranded(self.slot, 950, Ticket.State.TESTED)
        record_open_merge_request(self.ticket)
        self.task = e2e_task(self.ticket)

    def _publish(self, merge_request: OpenMergeRequest | None = None, *, ref: str = "") -> str:
        printed = StringIO()
        with (merge_request or OpenMergeRequest(self.slot.local_head)).served():
            call_command("started_tickets", "publish", ref or str(self.ticket.pk), stdout=printed)
        return printed.getvalue()

    def _as_this_run(self) -> None:
        self.monkeypatch.setenv(RUN_TASK_ENV, str(self.task.pk))

    def _refused(self, *, ref: str = "") -> str:
        origin_before = self.slot.origin_head
        with OpenMergeRequest(self.slot.local_head).served(), pytest.raises(CommandError) as refused:
            call_command("started_tickets", "publish", ref or str(self.ticket.pk))
        assert self.slot.origin_head == origin_before
        return str(refused.value)

    def test_the_checkouts_commit_is_pushed_and_printed_with_the_merge_request_head_read_back(self) -> None:
        head = self.slot.local_head

        printed = self._publish()

        assert self.slot.origin_head == head
        assert f"pushed {BRANCH} {head}" in printed
        assert f"merge request head {head} carries every pushed commit" in printed
        assert (push_jobs(), push_job.acted_on(self.ticket)) == ([], "")

    def test_a_run_recorded_at_the_published_head_is_an_executed_spec(self) -> None:
        assert e2e_spec_unexecuted_error(self.task, phase="e2e") == E2E_SPEC_UNEXECUTED_ERROR
        self._publish()

        record_green_e2e_run(self.ticket, self.slot.origin_head)

        assert e2e_spec_unexecuted_error(self.task, phase="e2e") == ""

    def test_with_nothing_ahead_nothing_is_pushed_and_an_attempt_with_no_commit_and_no_run_is_judged_as_before(
        self,
    ) -> None:
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        printed = self._publish()

        assert printed == "nothing to push\n"
        assert e2e_spec_unexecuted_error(self.task, phase="e2e") == E2E_SPEC_UNEXECUTED_ERROR
        assert push_jobs() == []

    def test_a_remote_that_moved_is_merged_once_and_pushed_never_forced(self) -> None:
        self.slot.diverge_origin(self.root)

        printed = self._publish()

        assert f"pushed {BRANCH} {self.slot.local_head}" in printed
        assert self.slot.origin_head == self.slot.local_head
        assert "someone else" in git("log", "--format=%s", BRANCH, cwd=self.slot.origin)

    def test_divergence_recovery_merges_the_push_repository_when_fetch_names_another(self) -> None:
        self.slot.diverge_origin(self.root)
        pushed_tip = self.slot.origin_head
        local_tip = self.slot.local_head
        other = self.root / "fetch.git"
        git("init", "-q", "--bare", str(other), cwd=self.slot.path)
        unrelated_tip = git("commit-tree", "HEAD^{tree}", "-p", "HEAD~1", "-m", "only in fetch", cwd=self.slot.path)
        ref = f"refs/heads/{BRANCH}"
        git("push", "-q", str(other), f"{unrelated_tip}:{ref}", cwd=self.slot.path)
        git("remote", "set-url", "--push", "origin", str(self.slot.origin), cwd=self.slot.path)
        git("remote", "set-url", "origin", str(other), cwd=self.slot.path)

        request = push_job.Request(path=str(self.slot.path), branch=BRANCH, sha=local_tip)
        [pushed] = push_job.push_now(self.ticket.pk, [request])["pushes"]

        parents = git("rev-list", "--parents", "-1", ref, cwd=self.slot.path).split()[1:]
        assert parents == [local_tip, pushed_tip]
        assert pushed["landed"], pushed
        assert self.slot.origin_head == self.slot.local_head
        assert git("rev-parse", ref, cwd=other) == unrelated_tip

    def _squash_the_pushed_work(self) -> str:
        self.slot.commit("more.txt")
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        git("reset", "-q", "--soft", "main", cwd=self.slot.path)
        git("commit", "-q", "-m", "squashed", cwd=self.slot.path)
        return self.slot.local_head

    def test_a_squashed_branch_whose_remote_gained_nothing_is_refused_and_never_merged_with_what_it_dropped(
        self,
    ) -> None:
        squashed = self._squash_the_pushed_work()
        pushed_before_squash = self.slot.origin_head

        refusal = self._refused()

        assert "non-fast-forward" in refusal
        assert self.slot.local_head == squashed
        assert git("rev-list", "--merges", "--count", BRANCH, cwd=self.slot.path) == "0"
        assert self.slot.origin_head == pushed_before_squash

    def test_a_squashed_branch_whose_remote_also_gained_a_commit_is_refused_and_not_merged(self) -> None:
        squashed = self._squash_the_pushed_work()
        self.slot.diverge_origin(self.root)
        elsewhere = self.slot.origin_head

        refusal = self._refused()

        assert "non-fast-forward" in refusal
        assert self.slot.local_head == squashed
        assert git("rev-list", "--merges", "--count", BRANCH, cwd=self.slot.path) == "0"
        assert self.slot.origin_head == elsewhere

    def test_a_branch_with_no_reflog_is_not_merged_because_nothing_proves_the_merge_safe(self) -> None:
        self.slot.diverge_origin(self.root)
        git("reflog", "expire", "--expire=now", "--all", cwd=self.slot.path)
        elsewhere = self.slot.origin_head

        refusal = self._refused()

        assert "non-fast-forward" in refusal
        assert self.slot.origin_head == elsewhere

    def test_a_refused_second_checkout_reports_the_commit_already_pushed_from_the_first(self) -> None:
        second = Slot.build(self.root, repo="another-repo")
        record_checkout(self.ticket, second, repo="another-repo")
        git("checkout", "-q", "-b", "scratch", cwd=second.path)
        origin_before = second.origin_head

        with pytest.raises(CommandError) as refused:
            self._publish()

        assert self.slot.origin_head == self.slot.local_head
        assert second.origin_head == origin_before
        assert f"pushed {BRANCH} {self.slot.local_head}" in str(refused.value)
        assert "scratch" in str(refused.value)

    def test_a_checkout_on_another_branch_is_refused_naming_the_branch_it_is_on_and_no_queue(self) -> None:
        git("checkout", "-q", "-b", "scratch", cwd=self.slot.path)

        refusal = self._refused()

        assert "scratch" in refusal
        assert "queued" not in refusal

    def test_a_detached_checkout_is_refused_naming_its_detached_head(self) -> None:
        git("checkout", "-q", "--detach", cwd=self.slot.path)

        assert "detached HEAD" in self._refused()

    def test_a_commit_made_off_the_recorded_branch_is_not_read_so_nothing_is_pushed(self) -> None:
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        git("checkout", "-q", "--detach", cwd=self.slot.path)
        self.slot.commit("detached-work")
        published = self.slot.origin_head

        printed = self._publish()

        assert printed == "nothing to push\n"
        assert self.slot.origin_head == published != git("rev-parse", "HEAD", cwd=self.slot.path)

    def test_a_remote_nobody_can_read_is_refused_naming_its_branch_instead_of_reporting_nothing_to_push(self) -> None:
        self.monkeypatch.setattr(live_remote, "run_with_status", FlakyRemote(failures=99))

        assert f"the remote of {BRANCH} could not be read" in self._refused()

    def test_a_push_the_drain_has_queued_is_refused_naming_its_job(self) -> None:
        request = push_job.Request(path=str(self.slot.path), branch=BRANCH, sha=self.slot.local_head)
        queued = push_job.queue(self.ticket.pk, [request])

        assert queued[:8] in self._refused()

    def test_a_merge_request_head_nobody_can_read_is_reported_after_the_bounded_reads_and_the_push_stands(self) -> None:
        forge = OpenMergeRequest()

        printed = self._publish(forge)

        assert self.slot.origin_head == self.slot.local_head
        assert "merge request head unreadable" in printed
        assert forge.reads == publish.READ_BACK_ATTEMPTS

    def test_a_merge_request_head_the_forge_has_not_moved_yet_is_read_again_and_reported_as_not_carrying(self) -> None:
        forge = OpenMergeRequest(self.slot.origin_head)

        printed = self._publish(forge)

        assert (self.slot.origin_head, forge.reads) == (self.slot.local_head, publish.READ_BACK_ATTEMPTS)
        assert f"merge request head {forge.head} does not carry every pushed commit yet" in printed

    def test_a_merge_request_head_the_forge_moves_during_the_pause_is_reported_as_carrying(self) -> None:
        forge = OpenMergeRequest(self.slot.origin_head)
        pushed = self.slot.local_head

        with patch.object(publish, "time") as clock:
            clock.sleep.side_effect = lambda _seconds: setattr(forge, "head", pushed)
            printed = self._publish(forge)

        assert (forge.reads, printed.splitlines()[-1]) == (
            2,
            f"merge request head {pushed} carries every pushed commit",
        )

    def test_a_self_reviewed_ticket_with_no_merge_request_is_pushed_and_says_so_without_waiting_for_the_forge(
        self,
    ) -> None:
        self.ticket.pull_requests.all().delete()
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.SELF_REVIEWED)

        with patch.object(publish, "time") as clock:
            printed = self._publish()

        assert (self.slot.origin_head, printed.splitlines()[-1], clock.sleep.called) == (
            self.slot.local_head,
            "no open merge request is recorded for this ticket",
            False,
        )

    def test_a_checkout_row_with_no_path_is_skipped_instead_of_reading_the_working_directory(self) -> None:
        Worktree.objects.create(ticket=self.ticket, overlay=self.ticket.overlay, repo_path="no-path", branch=BRANCH)
        self.monkeypatch.chdir(self.slot.path)

        printed = self._publish()

        assert (self.slot.origin_head, printed.count(f"pushed {BRANCH}")) == (self.slot.local_head, 1)

    def test_a_run_naming_its_issue_number_publishes_its_own_ticket_when_another_ticket_has_that_number_as_pk(
        self,
    ) -> None:
        number = self.ticket.issue_number
        Ticket.objects.create(pk=int(number), overlay=self.ticket.overlay, issue_url=f"{self.ticket.issue_url}1")
        self._as_this_run()

        printed = self._publish(ref=number)

        assert (self.slot.origin_head, f"pushed {BRANCH}" in printed) == (self.slot.local_head, True)

    def test_a_run_naming_another_ticket_is_refused_and_pushes_nothing(self) -> None:
        other = Ticket.objects.create(overlay=self.ticket.overlay, issue_url=f"{self.ticket.issue_url}1")
        self._as_this_run()

        assert "not the ticket of the run" in self._refused(ref=str(other.pk))

    def test_an_unknown_ticket_is_refused(self) -> None:
        with pytest.raises(CommandError, match="no ticket"):
            call_command("started_tickets", "publish", "987654")

    def test_an_invalid_run_task_is_refused_without_a_traceback_or_a_push(self) -> None:
        for task_id in ("malformed", str(self.task.pk + 100000)):
            self.monkeypatch.setenv(RUN_TASK_ENV, task_id)

            assert "run task" in self._refused()

    def test_a_run_named_only_by_the_request_scope_is_held_to_its_own_ticket(self) -> None:
        other = Ticket.objects.create(overlay=self.ticket.overlay, issue_url=f"{self.ticket.issue_url}1")
        with scoped_environ({RUN_TASK_ENV: str(self.task.pk)}):
            assert "not the ticket of the run" in self._refused(ref=str(other.pk))
        with scoped_environ({RUN_TASK_ENV: str(self.task.pk + 100000)}):
            assert "names no run task" in self._refused()


class TestAFixRoundsPushOntoItsOpenMergeRequest(TestCase):
    """A fix round's head reaches its open merge request once its review passed; the landed push posts that note."""

    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        monkeypatch.setattr(publish, "READ_BACK_PAUSE_SECONDS", 0.0)
        monkeypatch.delenv(RUN_TASK_ENV, raising=False)
        no_head_is_held(monkeypatch)

    def setUp(self) -> None:
        self.ticket = stranded(self.slot, 951, Ticket.State.PR_OPENED)
        waive_rubric(self.ticket)
        self.pr_url = record_open_merge_request(self.ticket).url
        self.ticket.merge_extra(merge_into_dicts={"pr_url_by_branch": {BRANCH: self.pr_url}})
        allow_forge_repos(_SLUG)
        self.forge = _NoteForge(self.slot.origin_head)
        self.enterContext(patch("teatree.core.review.self_review_note._code_host", return_value=self.forge))

    def _pushed_reviewed_and_looked_at(self) -> str:
        pushed = self.slot.local_head
        with OpenMergeRequest(pushed).served():
            call_command("started_tickets", "publish", str(self.ticket.pk), stdout=StringIO())
            [review] = self.ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING)
            assert self.slot.origin_head != pushed
            review.claim(claimed_by="headless-reviewer")
            assert record_result_envelope(review, _envelope(reviewed_sha=pushed), phase="reviewing").error == ""
            with self.captureOnCommitCallbacks(execute=True):
                call_command("started_tickets", "publish", str(self.ticket.pk), stdout=StringIO())
        assert self.slot.origin_head == pushed
        assert not AutoReviewDispatch.objects.filter(slug=_SLUG, pr_id=58).exists()
        self.forge.live_head = pushed
        [look] = DBTaskResult.objects.filter(task_path=publish_self_review_notes.module_path)
        publish_self_review_notes.call(*look.args_kwargs["args"])
        return pushed

    def test_a_clean_review_of_the_pushed_commit_posts_its_note(self) -> None:
        pushed = self._pushed_reviewed_and_looked_at()

        [note] = self.forge.notes
        assert f"sha={pushed} verdict=merge_safe" in str(note["body"])

    def test_the_clean_review_of_the_pushed_commit_takes_over_the_standing_hold_note(self) -> None:
        held = f"{MARKER_PREFIX} sha={self.slot.origin_head} verdict=hold findings=ab12 -->\n**Code review: hold**"
        self.forge.notes.append({"id": 1, "body": held})

        pushed = self._pushed_reviewed_and_looked_at()

        [note] = self.forge.notes
        assert f"sha={pushed} verdict=merge_safe" in str(note["body"])
