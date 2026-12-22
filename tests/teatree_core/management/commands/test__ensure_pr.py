"""A hook-opened MR opens only on a merge_safe self-review of the branch tip, and gets its note right after."""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.tasks import task_backends
from django.test import TestCase

from teatree.core.gates.orphan_guard import BranchReport, BranchStatus
from teatree.core.management.commands import _ensure_pr as ensure_pr_mod
from teatree.core.management.commands import pr as pr_command
from teatree.core.models import PendingPullRequest, PullRequest, Task, Ticket, Worktree
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.ticket_status import record_ship_checks
from teatree.core.provision import followup_adopt
from teatree.core.provision.worktree_adopt import WorktreeAdoptError
from tests._branch_change import one_commit_branch
from tests._git_repo import make_git_repo, run_git
from tests._send_gate import allow_forge_repos
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review, head
from tests.teatree_core.pr_command._shared import _MOCK_OVERLAY

PR_URL = "https://github.com/souliane/teatree/pull/999"
TIP = head(5)

pytestmark = pytest.mark.usefixtures("clean_guard_rails")


class _Forge:
    def __init__(self) -> None:
        self.notes: list[str] = []
        self.live_head = TIP

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self.live_head

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        return [{"body": body} for body in self.notes]

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> dict[str, object]:
        self.notes.append(body)
        return {"id": len(self.notes)}


class TestTheHookOpensOnlyASelfReviewedTip(TestCase):
    def setUp(self) -> None:
        allow_forge_repos("souliane/teatree")
        self.host = MagicMock()
        self.host.create_pr.return_value = {"web_url": PR_URL}
        self.host.current_user.return_value = "souliane"
        self.forge = _Forge()

    def _ensure_pr(self, status: BranchStatus = BranchStatus.PUSHED_ORPHAN) -> dict[str, object]:
        open_pr_url = PR_URL if status is BranchStatus.OPEN_PR else ""
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(ensure_pr_mod, "code_host_for_repo_from_overlay", return_value=self.host),
            patch.object(pr_command.git, "current_branch", return_value="feat-q"),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@github.com:souliane/teatree.git"),
            patch.object(ensure_pr_mod.git, "run", return_value=TIP),
            patch("teatree.core.push.opening_wait.local_tip", return_value=TIP),
            one_commit_branch(("feat: cool thing", "body")),
            patch.object(ensure_pr_mod, "verify_pr_exists", return_value=MagicMock(confirmed=True)),
            patch.object(ensure_pr_mod, "evaluate_ship_diff_gates", return_value=None),
            patch("teatree.core.review.self_review_note._code_host", return_value=self.forge),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".", branch="feat-q", status=status, ahead_count=2, open_pr_url=open_pr_url
                ),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return cast("dict[str, object]", call_command("pr", "ensure-pr"))

    def _owned_ticket(self) -> Ticket:
        ticket = author_ticket(state=Ticket.State.CODED)
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="feat-q")
        return ticket

    def _looks(self) -> list[list[object]]:
        return [
            queued.args for queued in task_backends["default"].results if queued.task.name == "retry_self_review_note"
        ]

    def _ensure_pr_of_a_branch_no_ticket_owns(self) -> dict[str, object]:
        def record_checkout(ticket: Ticket, **_checkout: object) -> Worktree:
            return Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="feat-q")

        task_backends["default"].results.clear()
        with patch.object(followup_adopt, "adopt_worktree_for_ticket", side_effect=record_checkout):
            return self._ensure_pr()

    def test_a_branch_no_ticket_owns_opens_and_lands_on_its_own_ticket(self) -> None:
        result = self._ensure_pr_of_a_branch_no_ticket_owns()

        assert result["url"] == PR_URL
        assert not PendingPullRequest.objects.filter(branch="feat-q").exists()
        ticket = Ticket.objects.get(issue_url="auto:feat-q")
        assert PullRequest.objects.filter(ticket=ticket, url=PR_URL).exists()

    def test_the_review_of_a_branch_no_ticket_owns_is_queued_once_its_mr_is_open(self) -> None:
        self._ensure_pr_of_a_branch_no_ticket_owns()

        ticket = Ticket.objects.get(issue_url="auto:feat-q")
        [review] = ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING)
        assert f"head={TIP}" in review.execution_reason
        assert self._looks() == [[ticket.pk, PR_URL, 1, TIP]]
        assert self.forge.notes == []

    def test_a_checkout_that_cannot_be_put_on_a_ticket_still_gets_its_mr(self) -> None:
        refusal = WorktreeAdoptError("not a git worktree")
        with patch.object(followup_adopt, "adopt_worktree_for_ticket", side_effect=refusal):
            result = self._ensure_pr()

        assert result["url"] == PR_URL
        assert not Ticket.objects.filter(issue_url="auto:feat-q").exists()

    def test_a_branch_already_on_its_own_ticket_opens_without_a_review(self) -> None:
        ticket = Ticket.objects.create(issue_url="auto:feat-q", overlay="test")
        checkout = make_git_repo(Path(self.enterContext(TemporaryDirectory())) / "repo")
        run_git(checkout, "remote", "add", "origin", "https://github.com/souliane/teatree.git")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="souliane/teatree",
            branch="feat-q",
            extra={"worktree_path": str(checkout)},
        )

        result = self._ensure_pr()

        assert result["url"] == PR_URL
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1

    @staticmethod
    def _reviews_of_the_tip() -> list[str]:
        dispatches = AutoReviewDispatch.objects.filter(slug="souliane/teatree", pr_id=999, head_sha=TIP)
        return [dispatch.task.status for dispatch in dispatches]

    def test_a_push_onto_an_open_mr_arms_no_review_before_the_push_lands(self) -> None:
        ticket = self._owned_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.PR_OPENED)

        result = self._ensure_pr(BranchStatus.OPEN_PR)

        assert result["skipped"] == "open PR exists"
        assert self._reviews_of_the_tip() == []

    def test_an_unreviewed_tip_is_owed_without_queueing_a_review_mid_coding(self) -> None:
        ticket = self._owned_ticket()
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(4))

        result = self._ensure_pr()

        self.host.create_pr.assert_not_called()
        assert TIP[:12] in str(result["skipped"])
        assert not ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).exists()

    def test_a_reviewed_tip_opens_and_gets_its_self_review_note(self) -> None:
        ticket = self._owned_ticket()
        completed_self_review(ticket, "merge_safe", reviewed_sha=TIP)
        record_ship_checks(ticket, TIP)

        result = self._ensure_pr()

        assert result["url"] == PR_URL
        [note] = self.forge.notes
        assert f"sha={TIP}" in note

    def test_a_forge_still_showing_the_older_head_gets_a_later_look_at_the_pushed_tip(self) -> None:
        ticket = self._owned_ticket()
        completed_self_review(ticket, "merge_safe", reviewed_sha=TIP)
        record_ship_checks(ticket, TIP)
        self.forge.live_head = head(4)
        results = task_backends["default"].results
        results.clear()

        self._ensure_pr()

        assert self.forge.notes == []
        [look] = [queued for queued in results if queued.task.name == "retry_self_review_note"]
        assert look.args == [ticket.pk, PR_URL, 1, TIP]
        assert not ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).exists()
