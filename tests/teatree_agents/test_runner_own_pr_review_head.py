"""A review of the loop's own pull request is dispatched at the head its checkout and the forge share.

Real git under a temporary origin and a real ticket checkout; only the forge reads, the process table and
the SDK child are doubles. The SDK double RAISES when a held dispatch opens it, so a guard that holds one
instruction too late fails with the spawn itself rather than with a soft assertion.
"""

import shutil
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.agents import own_pr_review_head as guard
from teatree.agents.own_pr_review_head import HoldCause
from teatree.core.backend_protocols import PrMergeState
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.factory.stuck_ticket_halt import REPEATED_PARK_THRESHOLD, ticket_halt_is_current
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.task_failure_taxonomy import REVIEW_UNRECORDABLE_PREFIX
from teatree.core.models import (
    AutoReviewDispatch,
    DeferredQuestion,
    PullRequest,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.core.models.review_checkout import gate_review_reason
from teatree.core.models.task_checkout import task_checkout_path
from teatree.core.models.usage_window_state import REVIEW_HELD_PREFIX
from teatree.core.worktree.checkout_state import checkout_state
from teatree.utils import git_forge
from teatree.utils.git_run import git_env_non_interactive
from tests._git_repo import make_git_repo, run_git
from tests.factories import TicketFactory, WorktreeFactory
from tests.teatree_agents.test_runner_review_recordability_gate import _ReviewDispatchProbe

_SLUG = "o/r"
_PR_ID = 41
_PR_URL = f"https://github.com/{_SLUG}/pull/{_PR_ID}"
_BRANCH = "feat/own-pr"
_READABLE_TABLE = ProcessTable(frozenset(), "test-table")
_UNREADABLE_TABLE = ProcessTable(frozenset(), "", ("no process table in this venue",))


class _PrRepo:
    """A real origin publishing the PR head under ``refs/pull/41/head``, and a ticket checkout cloned from it."""

    def __init__(self, root: Path) -> None:
        self.origin = make_git_repo(root / "origin.git", bare=True)
        self.author = make_git_repo(root / "author")
        run_git(self.author, "remote", "add", "origin", str(self.origin))
        run_git(self.author, "push", "-q", "origin", "main")
        run_git(self.author, "checkout", "-q", "-b", _BRANCH)
        self.base = self.publish("a.txt")
        self.checkout = root / "checkout"
        run_git(root, "clone", "-q", str(self.origin), str(self.checkout))
        run_git(self.checkout, "checkout", "-q", _BRANCH)
        self.point_origin_at(_SLUG)

    def point_origin_at(self, slug: str, *, host: str = "github.com") -> None:
        url = f"https://{host}/{slug}.git"
        run_git(self.checkout, "config", "remote.origin.url", url)
        run_git(self.checkout, "config", f"url.{self.origin}.insteadOf", url)

    def publish(self, name: str) -> str:
        (self.author / name).write_text(name)
        run_git(self.author, "add", name)
        run_git(self.author, "commit", "-q", "-m", name)
        run_git(self.author, "push", "-q", "origin", f"HEAD:refs/heads/{_BRANCH}", f"HEAD:refs/pull/{_PR_ID}/head")
        return run_git(self.author, "rev-parse", "HEAD")

    def commit_locally(self, name: str) -> str:
        (self.checkout / name).write_text(name)
        run_git(self.checkout, "add", name)
        run_git(self.checkout, "commit", "-q", "-m", name)
        return self.head()

    def head(self) -> str:
        return run_git(self.checkout, "rev-parse", "HEAD")


@dataclass
class _Forge:
    """What the forge answers about the pull request; an empty ``head``/``state`` is an unreadable read."""

    head: str
    state: str = "OPEN"
    checks: str = "green"
    explode: bool = False
    head_reads: tuple[str, ...] | None = None

    def query(self) -> SimpleNamespace:
        return SimpleNamespace(pr_merge_state=self.merge_state, required_checks_status=lambda: self.checks)

    def merge_state(self) -> PrMergeState:
        if self.explode:
            raise ConnectionError(self.state)
        return PrMergeState(state=self.state, merge_commit_oid="")

    def head_read(self) -> LiveHeadRead:
        return LiveHeadRead(sha=self.head, unreadable=not self.head)


class _OwnPrReviewCase(_ReviewDispatchProbe):
    def setUp(self) -> None:
        super().setUp()
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.repo = _PrRepo(root)

    def own_ticket(
        self, *, extra: dict[str, object] | None = None, issue_url: str = _PR_URL, repo_path: str = _SLUG
    ) -> Ticket:
        ticket = TicketFactory.create(role=Ticket.Role.AUTHOR, issue_url=issue_url, extra=extra or {})
        WorktreeFactory(
            ticket=ticket, repo_path=repo_path, branch=_BRANCH, extra={"worktree_path": str(self.repo.checkout)}
        )
        return ticket

    def review(
        self,
        forge: _Forge,
        ticket: Ticket | None = None,
        *,
        table: ProcessTable | Callable[..., ProcessTable] = _READABLE_TABLE,
        phase: str = "reviewing",
        task: Task | None = None,
    ) -> Task:
        with ExitStack() as stack:
            self.for_ref = stack.enter_context(patch.object(guard.CodeHostQuery, "for_ref", return_value=forge.query()))
            if forge.head_reads is None:
                self.live_head = stack.enter_context(
                    patch.object(guard, "live_head_at", return_value=forge.head_read())
                )
            else:
                reads = (LiveHeadRead(sha=head, unreadable=not head) for head in forge.head_reads)
                self.live_head = stack.enter_context(patch.object(guard, "live_head_at", side_effect=reads))
            reads_table = table if callable(table) else lambda **_: table
            stack.enter_context(patch.object(guard, "read_process_table", side_effect=reads_table))
            return self._dispatch(ticket or self.own_ticket(), phase=phase, task=task)

    def reviewed_sha(self, ticket: Ticket) -> str:
        ticket.refresh_from_db()
        return str(ticket.extra.get("reviewed_sha", ""))

    def assert_brief_reviews(self, head: str, file_name: str) -> None:
        brief = self.briefs[-1]
        assert f"the head under review is {head}" in brief
        assert f"+++ b/{file_name}" in brief


class TestACleanCheckoutBehindTheForgeHeadIsAdvanced(_OwnPrReviewCase):
    def test_one_dispatch_moves_the_checkout_stamps_the_head_and_reviews_it(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()

        self.review(_Forge(head), ticket)

        assert self.spawned, "a clean checkout one commit behind must be brought level and then reviewed"
        assert self.repo.head() == head
        assert self.reviewed_sha(ticket) == head
        self.assert_brief_reviews(head, "b.txt")

    def test_the_pull_request_repo_selects_a_bare_checkout_after_another_repo(self) -> None:
        head = self.repo.publish("b.txt")
        other = make_git_repo(self.repo.checkout.parent / "other")
        other_head = run_git(other, "rev-parse", "HEAD")
        ticket = TicketFactory.create(role=Ticket.Role.AUTHOR, issue_url=_PR_URL, repos=["other", "r"])
        WorktreeFactory(ticket=ticket, repo_path="other", extra={"worktree_path": str(other)})
        WorktreeFactory(ticket=ticket, repo_path="r", branch=_BRANCH, extra={"worktree_path": str(self.repo.checkout)})

        self.review(_Forge(head), ticket)

        assert self.spawned
        assert self.repo.head() == head
        assert run_git(other, "rev-parse", "HEAD") == other_head
        assert self.reviewed_sha(ticket) == head
        self.assert_brief_reviews(head, "b.txt")

    def test_a_missing_legacy_checkout_does_not_hide_the_live_pull_request_checkout(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        WorktreeFactory(
            ticket=ticket,
            repo_path="r",
            branch=_BRANCH,
            extra={"worktree_path": str(self.repo.checkout.parent / "removed")},
        )

        self.review(_Forge(head), ticket)

        assert self.spawned
        assert self.repo.head() == head
        self.assert_brief_reviews(head, "b.txt")

    def test_a_queued_bare_repo_keeps_the_direct_pr_target_when_a_sibling_pr_is_recorded(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket(repo_path="r")
        PullRequest.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            url="https://github.com/sibling/r/pull/42",
            repo="sibling/r",
            iid="42",
        )
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="reviewing",
            execution_reason=gate_review_reason(head, "r"),
        )

        self.review(_Forge(head), ticket, task=task)

        assert task_checkout_path(task) == str(self.repo.checkout)
        assert self.spawned
        assert self.repo.head() == head
        self.assert_brief_reviews(head, "b.txt")

    def test_a_stamped_head_the_checkout_lags_is_brought_level_before_the_brief_is_built(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket(extra={"reviewed_sha": head})

        self.review(_Forge(head), ticket)

        assert self.repo.head() == head
        self.assert_brief_reviews(head, "b.txt")

    def test_a_clean_checkout_left_on_another_branch_goes_back_to_the_ticket_branch_and_is_reviewed(self) -> None:
        head = self.repo.publish("b.txt")
        run_git(self.repo.checkout, "checkout", "-q", "-b", "other")
        ticket = self.own_ticket()

        self.review(_Forge(head), ticket)

        assert run_git(self.repo.checkout, "branch", "--show-current") == _BRANCH
        assert self.repo.head() == head
        assert self.spawned

    def test_pending_checks_do_not_hold_the_advance(self) -> None:
        head = self.repo.publish("b.txt")

        self.review(_Forge(head, checks="pending"))

        assert self.repo.head() == head
        assert self.spawned

    def test_a_trusted_checkout_stays_trusted_at_the_new_head(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        worktree = Worktree.objects.get(ticket=ticket)
        worktree.merge_extra(set_keys={"attested_state": checkout_state(self.repo.checkout).digest})

        self.review(_Forge(head), ticket)

        worktree.refresh_from_db()
        assert worktree.get_extra()["attested_state"] == checkout_state(self.repo.checkout).digest
        assert worktree.get_extra()["checkout_custody"]["anchor"] == checkout_state(self.repo.checkout).digest

    def test_fetch_uses_a_noninteractive_environment_and_a_timeout(self) -> None:
        head = self.repo.publish("b.txt")
        with patch.object(git_forge, "run_bounded_group", wraps=git_forge.run_bounded_group) as run:
            self.review(_Forge(head))

        fetch = next(call for call in run.call_args_list if "fetch" in call.args[0])
        assert fetch.kwargs["env"] == git_env_non_interactive()
        assert fetch.kwargs["timeout"] == guard._FETCH_TIMEOUT_SECONDS

    def test_an_untrusted_checkout_is_not_made_trusted_by_the_advance(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()

        self.review(_Forge(head), ticket)

        assert "attested_state" not in Worktree.objects.get(ticket=ticket).get_extra()


class TestACheckoutAheadOfTheForgeHeadIsReviewedBeforeItIsPushed(_OwnPrReviewCase):
    def test_one_dispatch_reviews_the_local_head_and_leaves_the_remote_where_it_was(self) -> None:
        ticket = self.own_ticket()
        ahead = self.repo.commit_locally("local.txt")

        task = self.review(_Forge(self.repo.base), ticket)

        task.refresh_from_db()
        assert self.spawned, "a clean checkout ahead of the forge head is reviewed at its own head in the same tick"
        assert not task.attempts.filter(error__startswith=REVIEW_HELD_PREFIX).exists()
        assert DeferredQuestion.objects.count() == 0
        assert self.reviewed_sha(ticket) == ahead
        self.assert_brief_reviews(ahead, "local.txt")
        assert run_git(self.repo.origin, "rev-parse", f"refs/heads/{_BRANCH}") == self.repo.base
        assert run_git(self.repo.origin, "rev-parse", f"refs/pull/{_PR_ID}/head") == self.repo.base

    def test_a_checkout_ahead_of_a_remote_that_takes_no_push_is_reviewed_without_a_hold(self) -> None:
        ticket = self.own_ticket()
        ahead = self.repo.commit_locally("local.txt")
        nowhere = str(self.repo.checkout.parent / "gone.git")
        run_git(self.repo.checkout, "remote", "set-url", "--push", "origin", nowhere)

        task = self.review(_Forge(self.repo.base), ticket)

        assert self.spawned
        assert not task.attempts.filter(error__startswith=REVIEW_HELD_PREFIX).exists()
        assert DeferredQuestion.objects.count() == 0
        assert self.reviewed_sha(ticket) == ahead


class TestAnEqualHeadDispatchesAtOnce(_OwnPrReviewCase):
    def test_gitlab_opened_merge_request_dispatches(self) -> None:
        ticket = self.own_ticket()
        ticket.issue_url = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR_ID}"
        ticket.save(update_fields=["issue_url"])
        self.repo.point_origin_at(_SLUG, host="gitlab.com")

        self.review(_Forge(self.repo.base, state="OPENED"), ticket)

        assert self.spawned
        assert self.reviewed_sha(ticket) == self.repo.base

    def test_the_head_is_stamped_and_the_review_opens_without_reaching_the_remote(self) -> None:
        ticket = self.own_ticket()
        shutil.rmtree(self.repo.origin)

        task = self.review(_Forge(self.repo.base), ticket)

        assert self.spawned
        assert self.reviewed_sha(ticket) == self.repo.base
        assert not task.attempts.filter(error__startswith=REVIEW_HELD_PREFIX).exists()

    def test_a_stale_ticket_object_restamps_the_database_head(self) -> None:
        ticket = self.own_ticket(extra={"reviewed_sha": self.repo.base})
        Ticket.objects.filter(pk=ticket.pk).update(extra={})

        self.review(_Forge(self.repo.base), ticket)

        assert self.spawned
        assert self.reviewed_sha(ticket) == self.repo.base


class TestAnUnsafeCheckoutIsHeldNotMoved(_OwnPrReviewCase):
    harness_must_not_open = True

    def assert_held(self, task: Task, ticket: Ticket, *, head: str, cause: str, questions: int) -> None:
        task.refresh_from_db()
        assert self.spawned == []
        assert self.repo.head() == head
        assert self.reviewed_sha(ticket) == ""
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before > timezone.now()
        attempt = task.attempts.order_by("-pk").first()
        assert attempt is not None
        assert attempt.error.startswith(REVIEW_HELD_PREFIX)
        assert cause in attempt.error
        assert attempt.result["summary"].startswith(REVIEW_HELD_PREFIX)
        assert (attempt.cost_usd, attempt.num_turns) == (None, None)
        assert DeferredQuestion.objects.count() == questions

    def test_runtime_source_clone_is_never_advanced_for_an_own_pr_review(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        reflog = (self.repo.checkout / ".git" / "logs" / "HEAD").read_bytes()

        with patch.object(guard, "is_managed_main_clone", return_value=True):
            task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause="runtime source clone", questions=0)
        assert (self.repo.checkout / ".git" / "logs" / "HEAD").read_bytes() == reflog

    def test_an_edited_tracked_file_is_held_and_asks_the_owner_once(self) -> None:
        head = self.repo.publish("b.txt")
        (self.repo.checkout / "a.txt").write_text("edited")
        ticket = self.own_ticket()
        before = self.repo.head()

        task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=before, cause=HoldCause.UNCOMMITTED, questions=1)

    def test_an_untracked_file_is_held_and_asks_the_owner_once(self) -> None:
        head = self.repo.publish("b.txt")
        (self.repo.checkout / "scratch.txt").write_text("notes")
        ticket = self.own_ticket()

        task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.UNCOMMITTED, questions=1)

    def test_an_equal_head_with_uncommitted_work_is_held_before_review(self) -> None:
        (self.repo.checkout / "a.txt").write_text("edited")
        ticket = self.own_ticket()

        task = self.review(_Forge(self.repo.base), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.UNCOMMITTED, questions=1)

    def test_an_equal_head_with_failed_checks_is_held_before_review(self) -> None:
        ticket = self.own_ticket()

        task = self.review(_Forge(self.repo.base, checks="failed"), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.CHECKS, questions=0)

    def test_an_equal_head_with_unreadable_checks_is_held_before_review(self) -> None:
        ticket = self.own_ticket()

        task = self.review(_Forge(self.repo.base, checks="unreadable"), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.CHECKS, questions=0)

    def test_a_ticket_stamp_that_does_not_persist_is_held(self) -> None:
        ticket = self.own_ticket()

        with patch.object(Ticket, "rearm_review_at", return_value=None):
            task = self.review(_Forge(self.repo.base), ticket)

        self.assert_held(
            task, ticket, head=self.repo.base, cause="the ticket did not record the forge head", questions=0
        )

    def test_a_reported_merge_success_without_a_head_move_is_held(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        real_git = guard.git.run_strict

        def missing_merge(*, repo: str, args: list[str]) -> str:
            if args[:2] == ["merge", "--ff-only"]:
                return ""
            return real_git(repo=repo, args=args)

        with patch.object(guard.git, "run_strict", side_effect=missing_merge):
            task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.NOT_LANDED, questions=0)

    def test_a_forge_head_that_moves_during_alignment_is_held(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()

        task = self.review(_Forge(head, head_reads=(head, "c" * 40)), ticket)

        self.assert_held(task, ticket, head=head, cause="the forge head moved during alignment", questions=0)

    def test_a_checkout_diverged_from_the_forge_head_is_held_and_asks_the_owner_once(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        diverged = self.repo.commit_locally("local.txt")

        task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=diverged, cause=HoldCause.UNPUSHED, questions=1)

    def test_the_owner_is_asked_once_per_distinct_state(self) -> None:
        head = self.repo.publish("b.txt")
        (self.repo.checkout / "a.txt").write_text("edited")
        ticket = self.own_ticket()
        before = self.repo.head()

        held = self.review(_Forge(head), ticket)
        repeated = self.review(_Forge(head), ticket, task=held)
        self.assert_held(repeated, ticket, head=before, cause=HoldCause.UNCOMMITTED, questions=1)

        (self.repo.checkout / "a.txt").write_text("edited again")
        changed = self.review(_Forge(head), ticket, task=held)
        self.assert_held(changed, ticket, head=before, cause=HoldCause.UNCOMMITTED, questions=2)

    def test_a_new_forge_head_asks_again_for_the_same_dirty_checkout(self) -> None:
        head = self.repo.publish("b.txt")
        (self.repo.checkout / "a.txt").write_text("edited")
        ticket = self.own_ticket()

        held = self.review(_Forge(head), ticket)
        next_head = self.repo.publish("c.txt")
        task = self.review(_Forge(next_head), ticket, task=held)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.UNCOMMITTED, questions=2)

    def test_two_pull_requests_with_the_same_dirty_digest_have_separate_questions(self) -> None:
        (self.repo.checkout / "a.txt").write_text("edited")
        first = self.own_ticket()
        second = self.own_ticket(issue_url=f"https://github.com/{_SLUG}/pull/{_PR_ID + 1}")

        self.review(_Forge(self.repo.base), first)
        task = self.review(_Forge(self.repo.base), second)

        self.assert_held(task, second, head=self.repo.base, cause=HoldCause.UNCOMMITTED, questions=2)

    def test_question_failure_rolls_back_the_attempt_and_park(self) -> None:
        (self.repo.checkout / "a.txt").write_text("edited")
        ticket = self.own_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        forge = _Forge(self.repo.base)
        with (
            patch.object(guard.CodeHostQuery, "for_ref", return_value=forge.query()),
            patch.object(guard, "live_head_at", return_value=forge.head_read()),
            patch.object(DeferredQuestion, "record", side_effect=RuntimeError("question write failed")),
            pytest.raises(RuntimeError, match="question write failed"),
        ):
            guard.prepare_own_pr_review_head(task, phase="reviewing")

        task.refresh_from_db()
        assert task.not_before is None
        assert task.attempts.count() == 0
        assert DeferredQuestion.objects.count() == 0

    def test_git_comparison_error_holds_without_an_owner_question(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        real_run = guard.run_with_status

        def comparison_error(*, repo: str, args: list[str], **kwargs: object) -> object:
            if args[0] == "merge-base":
                return SimpleNamespace(returncode=128)
            return real_run(repo=repo, args=args, **kwargs)

        with patch.object(guard, "run_with_status", side_effect=comparison_error):
            task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.NOT_COMPARABLE, questions=0)
        assert "git exited 128" in task.attempts.latest("pk").error

    def test_an_edited_checkout_on_another_branch_is_held_where_it_stands_without_a_question(self) -> None:
        head = self.repo.publish("b.txt")
        run_git(self.repo.checkout, "checkout", "-q", "-b", "other")
        (self.repo.checkout / "a.txt").write_text("edited")
        ticket = self.own_ticket()

        task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.WRONG_BRANCH, questions=0)

    def test_a_pull_request_head_the_remote_does_not_serve_is_held_without_a_question(self) -> None:
        head = self.repo.publish("b.txt")
        run_git(self.repo.origin, "update-ref", "-d", f"refs/pull/{_PR_ID}/head")
        ticket = self.own_ticket()

        task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.FETCH_FAILED, questions=0)

    def test_a_live_process_in_the_checkout_holds_the_advance(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        busy = ProcessTable(frozenset({self.repo.checkout}), "test-table")

        task = self.review(_Forge(head), ticket, table=busy)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.BUSY, questions=0)

    def test_a_checkout_that_changes_while_the_head_is_fetched_is_held(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()

        def racing_editor(**_: object) -> ProcessTable:
            (self.repo.checkout / "racer.txt").write_text("late edit")
            return _READABLE_TABLE

        task = self.review(_Forge(head), ticket, table=racing_editor)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.CHANGED, questions=0)

    def test_a_commit_landing_in_an_ahead_checkout_before_the_stamp_holds_the_review(self) -> None:
        ticket = self.own_ticket()
        self.repo.commit_locally("local.txt")
        landed: list[str] = []

        def committing_writer(**_: object) -> ProcessTable:
            landed.append(self.repo.commit_locally("late.txt"))
            return _READABLE_TABLE

        task = self.review(_Forge(self.repo.base), ticket, table=committing_writer)

        assert landed, "the ahead checkout is checked for live work before its head is stamped"
        self.assert_held(task, ticket, head=landed[0], cause=HoldCause.CHANGED, questions=0)

    def test_a_checkout_whose_head_cannot_be_read_is_held_without_a_question(self) -> None:
        ticket = self.own_ticket()
        git_head = self.repo.checkout / ".git" / "HEAD"
        git_head.write_text("ref: refs/heads/unborn\n")

        task = self.review(_Forge(self.repo.base), ticket)

        git_head.write_text(f"ref: refs/heads/{_BRANCH}\n")
        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.UNREADABLE_CHECKOUT, questions=0)

    def test_a_checkout_of_another_repository_is_held_without_a_question(self) -> None:
        head = self.repo.publish("b.txt")
        self.repo.point_origin_at("x/y")
        ticket = self.own_ticket()
        before = self.repo.head()

        task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=before, cause=HoldCause.OTHER_ORIGIN, questions=0)

    def test_a_same_slug_on_another_forge_is_held_without_a_question(self) -> None:
        head = self.repo.publish("b.txt")
        self.repo.point_origin_at(_SLUG, host="gitlab.com")
        ticket = self.own_ticket()

        task = self.review(_Forge(head), ticket)

        self.assert_held(task, ticket, head=self.repo.base, cause=HoldCause.OTHER_ORIGIN, questions=0)

    def test_a_ticket_with_no_checkout_is_held_without_a_question(self) -> None:
        ticket = TicketFactory.create(role=Ticket.Role.AUTHOR, issue_url=_PR_URL)

        task = self.review(_Forge(self.repo.base), ticket)

        self.assert_held(task, ticket, head=self.repo.head(), cause=HoldCause.NO_CHECKOUT, questions=0)


class TestARepeatedOwnerWorkHoldHaltsTheTicketOnce(_OwnPrReviewCase):
    def hold_repeatedly(self, ticket: Ticket, forge: _Forge, times: int, task: Task | None = None) -> Task:
        for _ in range(times):
            task = self.review(forge, ticket, task=task)
            TaskAttempt.objects.record_admission_hold(task.pk, "no seat")
        assert task is not None
        return task

    def test_the_ticket_halts_at_the_threshold_and_not_before(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        self.repo.commit_locally("local.txt")
        forge = _Forge(head)

        task = self.hold_repeatedly(ticket, forge, REPEATED_PARK_THRESHOLD - 1)
        ticket.refresh_from_db()
        assert not ticket_halt_is_current(ticket)

        self.hold_repeatedly(ticket, forge, 1, task)
        ticket.refresh_from_db()
        assert ticket_halt_is_current(ticket)
        assert HoldCause.UNPUSHED in ticket.extra["stuck_halt"]["reason"]
        assert head[:12] in ticket.extra["stuck_halt"]["reason"]

    def test_a_new_forge_head_restarts_the_count(self) -> None:
        head = self.repo.publish("b.txt")
        ticket = self.own_ticket()
        self.repo.commit_locally("local.txt")

        task = self.hold_repeatedly(ticket, _Forge(head), REPEATED_PARK_THRESHOLD - 1)
        self.hold_repeatedly(ticket, _Forge(self.repo.publish("c.txt")), REPEATED_PARK_THRESHOLD - 1, task)

        ticket.refresh_from_db()
        assert not ticket_halt_is_current(ticket)


class TestAnUnknownInputHoldsRatherThanAdmitting(_OwnPrReviewCase):
    harness_must_not_open = True

    def assert_held_at_a(self, task: Task, ticket: Ticket, cause: HoldCause) -> None:
        task.refresh_from_db()
        assert self.spawned == []
        assert self.repo.head() == self.repo.base
        assert self.reviewed_sha(ticket) == ""
        assert task.status == Task.Status.PENDING
        assert cause in task.attempts.order_by("-pk").first().error
        assert DeferredQuestion.objects.count() == 0

    def hold_for(self, cause: HoldCause, *, table: ProcessTable = _READABLE_TABLE, **forge: object) -> None:
        ticket = self.own_ticket()
        reads = _Forge(**{"head": self.repo.publish("b.txt"), **forge})
        self.assert_held_at_a(self.review(reads, ticket, table=table), ticket, cause)

    def test_failed_required_checks_at_the_forge_head(self) -> None:
        self.hold_for(HoldCause.CHECKS, checks="failed")

    def test_unreadable_required_checks_at_the_forge_head(self) -> None:
        self.hold_for(HoldCause.CHECKS, checks="unreadable")

    def test_an_unreadable_forge_head(self) -> None:
        self.hold_for(HoldCause.HEAD_UNREADABLE, head="")

    def test_an_unreadable_pull_request_state(self) -> None:
        self.hold_for(HoldCause.STATE_UNKNOWN, state="")

    def test_a_forge_read_that_raises(self) -> None:
        self.hold_for(HoldCause.FORGE_UNREADABLE, explode=True)

    def test_an_unreadable_process_table(self) -> None:
        self.hold_for(HoldCause.NO_PROCESS_EVIDENCE, table=_UNREADABLE_TABLE)

    def test_a_fetched_ref_that_is_not_the_head_the_forge_named(self) -> None:
        self.hold_for(HoldCause.FETCHED_OTHER, head="f" * 40)


class TestOtherRoutesAreUntouched(_OwnPrReviewCase):
    def test_a_reviewer_role_ticket_is_not_probed(self) -> None:
        ticket = TicketFactory.create(
            role=Ticket.Role.REVIEWER, issue_url=_PR_URL, extra={"reviewed_sha": self.repo.base}
        )

        self.review(_Forge(self.repo.publish("b.txt")), ticket)

        assert self.spawned
        self.for_ref.assert_not_called()
        self.live_head.assert_not_called()

    def test_an_auto_review_dispatch_task_is_not_probed(self) -> None:
        ticket = self.own_ticket(extra={"reviewed_sha": self.repo.base})
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        AutoReviewDispatch.objects.create(slug=_SLUG, pr_id=_PR_ID, head_sha=self.repo.base, pr_url=_PR_URL, task=task)

        self.review(_Forge(self.repo.publish("b.txt")), ticket, task=task)

        self.for_ref.assert_not_called()

    def test_a_settled_pull_request_keeps_the_recordability_refusal(self) -> None:
        head = self.repo.publish("b.txt")
        for index, state in enumerate(("MERGED", "CLOSED", "LOCKED")):
            with self.subTest(state=state):
                ticket = self.own_ticket(issue_url=f"https://github.com/{_SLUG}/pull/{_PR_ID + index}")
                task = self.review(_Forge(head, state=state), ticket)

                assert self.spawned == []
                assert task.status == Task.Status.FAILED
                assert task.attempts.order_by("-pk").first().error.startswith(REVIEW_UNRECORDABLE_PREFIX)
                assert task.not_before is None
                assert self.repo.head() == self.repo.base
                self.live_head.assert_not_called()

    def test_another_phase_is_not_probed(self) -> None:
        forge, ticket = _Forge(self.repo.publish("b.txt")), self.own_ticket()
        for phase in ("requesting_review",):
            with self.subTest(phase=phase):
                self.review(forge, ticket, phase=phase)

                self.for_ref.assert_not_called()
