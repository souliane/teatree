"""A pre-PR self-review follows its patch to a head that only merged the target in or committed its run record."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.core.merge import git_lineage
from teatree.core.models import Task, Ticket
from teatree.core.models.self_review import SelfReview
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.review import self_review_carry
from tests._git_repo import make_git_repo, run_git
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review
from tests.teatree_core.conftest import CommandOverlay

REPO = "org/second"


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    run_git(repo, "add", name)
    run_git(repo, "commit", "-q", "-m", f"edit {name}")
    return run_git(repo, "rev-parse", "HEAD")


class TestAMergeOfTheTargetBranchKeepsTheSelfReview(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin = make_git_repo(root / "origin")
        self.checkout = root / "checkout"
        run_git(root, "clone", "-q", str(self.origin), str(self.checkout))
        run_git(self.checkout, "checkout", "-q", "-b", "pr")
        self.reviewed = _commit(self.checkout, "feature.txt", "the reviewed patch\n")
        self.ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        WorktreeFactory(ticket=self.ticket, repo_path="org/first", branch="pr")
        WorktreeFactory(ticket=self.ticket, repo_path=REPO, branch="pr", extra={"worktree_path": str(self.checkout)})

    def _merge_of_main(self) -> str:
        _commit(self.origin, "main.txt", "main moves\n")
        run_git(self.checkout, "fetch", "-q", "origin")
        run_git(self.checkout, "merge", "-q", "--no-edit", "origin/main")
        return run_git(self.checkout, "rev-parse", "HEAD")

    def _pending_reviews(self) -> list[Task]:
        return list(self.ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING))

    def test_a_merge_safe_review_covers_the_head_that_merged_main_in(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)
        merged = self._merge_of_main()

        assert SelfReview.owed_before_open(self.ticket, merged, repo=REPO) == ""
        assert self._pending_reviews() == []

    def test_an_abbreviated_reviewed_head_is_followed_too(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed[:10])
        merged = self._merge_of_main()

        assert SelfReview.owed_before_open(self.ticket, merged, repo=REPO) == ""

    def test_a_commit_that_changes_the_patch_owes_a_fresh_review(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)
        self._merge_of_main()
        changed = _commit(self.checkout, "feature.txt", "the patch changed\n")

        assert changed[:12] in SelfReview.owed_before_open(self.ticket, changed, repo=REPO)
        assert len(self._pending_reviews()) == 1

    def test_a_merge_that_was_edited_by_hand_owes_a_fresh_review(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)
        _commit(self.origin, "main.txt", "main moves\n")
        run_git(self.checkout, "fetch", "-q", "origin")
        run_git(self.checkout, "merge", "-q", "--no-commit", "--no-ff", "origin/main")
        edited = _commit(self.checkout, "main.txt", "edited while merging\n")

        assert SelfReview.owed_before_open(self.ticket, edited, repo=REPO)
        assert len(self._pending_reviews()) == 1

    def test_a_head_no_checkout_holds_owes_a_fresh_review(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)
        merged = self._merge_of_main()

        assert SelfReview.owed_before_open(self.ticket, merged, repo="org/first")
        assert len(self._pending_reviews()) == 1

    def test_a_hold_follows_its_patch_as_well(self) -> None:
        completed_self_review(self.ticket, "hold", reviewed_sha=self.reviewed)
        merged = self._merge_of_main()

        assert "HOLD" in SelfReview.owed_before_open(self.ticket, merged, repo=REPO)
        assert self._pending_reviews() == []

    def _merge_of_a_local_only_target(self) -> str:
        run_git(self.checkout, "checkout", "-q", "-b", "local-main", "origin/main")
        moved = _commit(self.checkout, "unreviewed.txt", "never on the remote\n")
        run_git(self.checkout, "update-ref", "refs/remotes/origin/main", moved)
        run_git(self.checkout, "checkout", "-q", "pr")
        run_git(self.checkout, "merge", "-q", "--no-edit", "origin/main")
        return run_git(self.checkout, "rev-parse", "HEAD")

    def test_a_local_target_ref_moved_off_the_remote_tip_gives_no_carry(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)
        merged = self._merge_of_a_local_only_target()

        assert SelfReview.owed_before_open(self.ticket, merged, repo=REPO)
        assert len(self._pending_reviews()) == 1

    def test_an_unreachable_remote_gives_no_carry(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)
        merged = self._merge_of_main()
        run_git(self.checkout, "remote", "set-url", "origin", str(self.checkout.parent / "gone"))

        assert SelfReview.owed_before_open(self.ticket, merged, repo=REPO)
        assert len(self._pending_reviews()) == 1

    def test_the_lineage_is_measured_against_the_ref_the_fetch_returned(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)
        merged = self._merge_of_main()

        with (
            patch.object(self_review_carry, "fetch_base_and_heads", wraps=git_lineage.fetch_base_and_heads) as fetched,
            patch.object(self_review_carry, "local_lineage", wraps=git_lineage.local_lineage) as measured,
        ):
            assert SelfReview.owed_before_open(self.ticket, merged, repo=REPO) == ""

        fetched.assert_called_once_with(self.checkout, "main", (merged, self.reviewed))
        assert measured.call_args.args[1] == "refs/remotes/origin/main"


RUN_RECORD = "docs/run/RECORD.md"


class _RunRecordMetadata(MetadataHooks):
    self_review_neutral_paths = (RUN_RECORD,)


class _RunRecordOverlay(_RunRecordMetadata, CommandOverlay):
    pass


class TestACommitOfOnlyTheRunRecordKeepsTheSelfReview(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout = make_git_repo(root / "checkout")
        run_git(self.checkout, "checkout", "-q", "-b", "pr")
        (self.checkout / "docs" / "run").mkdir(parents=True)
        self.reviewed = _commit(self.checkout, "feature.txt", "the reviewed patch\n")
        self.ticket = author_ticket(state=Ticket.State.SELF_REVIEWED)
        WorktreeFactory(ticket=self.ticket, repo_path=REPO, branch="pr", extra={"worktree_path": str(self.checkout)})
        self.enterContext(
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": _RunRecordOverlay()})
        )
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.reviewed)

    def _pending_reviews(self) -> list[Task]:
        return list(self.ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING))

    def test_a_head_moved_by_a_run_record_commit_still_counts_as_reviewed(self) -> None:
        recorded = _commit(self.checkout, RUN_RECORD, "| self-review | worked |\n")

        assert SelfReview.owed_before_open(self.ticket, recorded, repo=REPO) == ""
        assert self._pending_reviews() == []

    def test_a_commit_that_also_changes_code_owes_a_fresh_review(self) -> None:
        (self.checkout / RUN_RECORD).write_text("| self-review | worked |\n", encoding="utf-8")
        run_git(self.checkout, "add", RUN_RECORD)
        changed = _commit(self.checkout, "feature.txt", "the patch changed\n")

        assert changed[:12] in SelfReview.owed_before_open(self.ticket, changed, repo=REPO)
        assert len(self._pending_reviews()) == 1

    def test_a_run_that_commits_its_record_on_every_phase_queues_no_review(self) -> None:
        for phase in ("reviewing", "shipping", "merging"):
            head = _commit(self.checkout, RUN_RECORD, f"| {phase} | worked |\n")

            assert SelfReview.owed_before_open(self.ticket, head, repo=REPO) == ""
        assert self._pending_reviews() == []
