"""Tests for :class:`BranchUpdateAttempt` — the merge-update idempotency ledger.

The claim bounds the sweep to ONE merge-update per ``(slug, pr_id, head_sha)``:
a PR that comes back red at the CURRENT base is never touched again, and a
failed update is not retried. A new commit re-arms exactly one fresh attempt.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.models import BranchUpdateAttempt
from teatree.core.models.branch_update_attempt import BranchUpdate
from teatree.utils.run import CommandFailedError
from tests._branch_repo_pair import BRANCH, commit, git, main_moves, make_repos

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

SLUG = "souliane/teatree"
HEAD = "feedfacecafebabe1234567890abcdef12345678"
NEW_HEAD = "0123456789abcdef0123456789abcdef01234567"


class TestClaimOncePerHead:
    def test_first_claim_returns_a_row(self) -> None:
        row = BranchUpdateAttempt.claim(slug=SLUG, pr_id=4029, head_sha=HEAD, overlay="teatree")

        assert row is not None
        assert row.slug == SLUG
        assert row.pr_id == 4029
        assert row.head_sha == HEAD
        assert row.overlay == "teatree"

    def test_second_claim_same_head_returns_none(self) -> None:
        first = BranchUpdateAttempt.claim(slug=SLUG, pr_id=4029, head_sha=HEAD)
        second = BranchUpdateAttempt.claim(slug=SLUG, pr_id=4029, head_sha=HEAD)

        assert first is not None
        assert second is None
        assert BranchUpdateAttempt.objects.count() == 1

    def test_new_head_re_arms_exactly_one_claim(self) -> None:
        BranchUpdateAttempt.claim(slug=SLUG, pr_id=4029, head_sha=HEAD)
        re_armed = BranchUpdateAttempt.claim(slug=SLUG, pr_id=4029, head_sha=NEW_HEAD)

        assert re_armed is not None
        assert BranchUpdateAttempt.objects.count() == 2

    def test_blank_slug_or_head_does_not_claim(self) -> None:
        assert BranchUpdateAttempt.claim(slug="", pr_id=1, head_sha=HEAD) is None
        assert BranchUpdateAttempt.claim(slug=SLUG, pr_id=1, head_sha="") is None
        assert BranchUpdateAttempt.objects.count() == 0

    def test_str_renders_slug_pr_and_short_head(self) -> None:
        row = BranchUpdateAttempt.claim(slug=SLUG, pr_id=4029, head_sha=HEAD)
        assert row is not None
        assert str(row) == f"branch-update-attempt<{row.pk}:{SLUG}#4029@{HEAD[:8]}>"


MR_URL = "https://gitlab.com/group/repo/-/merge_requests/7"
TARGET = "origin/main"


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    return make_repos(tmp_path, monkeypatch)


def _merge(work: Path, head: str) -> BranchUpdate:
    return BranchUpdateAttempt.merge_target(repo=str(work), branch=BRANCH, target=TARGET, pr_url=MR_URL, head_sha=head)


class TestMergeTarget:
    def test_a_checkout_git_cannot_read_after_the_fetch_is_left_alone(self, repos: tuple[Path, Path]) -> None:
        origin, work = repos
        before = git(work, "rev-parse", "HEAD")
        main_moves(origin, "main-only.txt", "main\n")

        with patch("teatree.utils.git.status_porcelain_strict", side_effect=CommandFailedError(["git"], 128, "", "")):
            update = _merge(work, before)

        assert update == BranchUpdate()
        assert git(work, "rev-parse", "HEAD") == before

    def test_a_clean_merge_is_one_merge_commit_the_target_adds_to_the_branch(self, repos: tuple[Path, Path]) -> None:
        origin, work = repos
        before = git(work, "rev-parse", "HEAD")
        main_moves(origin, "main-only.txt", "main\n")

        update = _merge(work, before)

        assert update.conflict == ""
        assert update.head == git(work, "rev-parse", "HEAD") != before
        assert git(work, "rev-parse", "HEAD^1") == before
        assert git(work, "rev-parse", "HEAD^2") == git(work, "rev-parse", TARGET)
        assert (work / "main-only.txt").read_text() == "main\n"
        assert git(work, "rev-parse", "HEAD^{tree}") == git(work, "merge-tree", "--write-tree", before, TARGET)
        assert BranchUpdateAttempt.objects.filter(slug="group/repo", pr_id=7, head_sha=before).count() == 1
        assert git(work, "rev-parse", f"origin/{BRANCH}") == before

    def test_a_conflict_leaves_the_checkout_as_it_was_and_returns_the_hunks(self, repos: tuple[Path, Path]) -> None:
        origin, work = repos
        commit(work, "shared.txt", "branch edit\n")
        before = git(work, "rev-parse", "HEAD")
        main_moves(origin, "shared.txt", "main edit\n")

        update = _merge(work, before)

        assert update.head == ""
        assert "<<<<<<<" in update.conflict
        assert "branch edit" in update.conflict
        assert "main edit" in update.conflict
        assert git(work, "rev-parse", "HEAD") == before
        assert git(work, "status", "--porcelain") == ""

    def test_a_head_already_tried_is_not_merged_again(self, repos: tuple[Path, Path]) -> None:
        origin, work = repos
        commit(work, "shared.txt", "branch edit\n")
        before = git(work, "rev-parse", "HEAD")
        main_moves(origin, "shared.txt", "main edit\n")
        _merge(work, before)

        again = _merge(work, before)

        assert again == BranchUpdate()
        assert BranchUpdateAttempt.objects.count() == 1

    def test_a_branch_holding_the_target_reports_its_tip_and_claims_nothing(self, repos: tuple[Path, Path]) -> None:
        _, work = repos
        tip = git(work, "rev-parse", "HEAD")

        assert _merge(work, tip) == BranchUpdate(head=tip)
        assert BranchUpdateAttempt.objects.count() == 0

    def test_a_dirty_checkout_is_left_alone(self, repos: tuple[Path, Path]) -> None:
        origin, work = repos
        before = git(work, "rev-parse", "HEAD")
        main_moves(origin, "main-only.txt", "main\n")
        (work / "feature.txt").write_text("unsaved\n")

        assert _merge(work, before) == BranchUpdate()
        assert git(work, "rev-parse", "HEAD") == before
        assert BranchUpdateAttempt.objects.count() == 0

    def test_a_checkout_on_another_branch_is_left_alone(self, repos: tuple[Path, Path]) -> None:
        origin, work = repos
        git(work, "checkout", "main")
        main_moves(origin, "main-only.txt", "main\n")

        assert _merge(work, git(work, "rev-parse", "HEAD")) == BranchUpdate()
        assert BranchUpdateAttempt.objects.count() == 0

    def test_an_unreadable_remote_changes_nothing(self, repos: tuple[Path, Path]) -> None:
        origin, work = repos
        before = git(work, "rev-parse", "HEAD")
        git(work, "remote", "set-url", "origin", str(origin) + "-gone")

        assert _merge(work, before) == BranchUpdate()
        assert BranchUpdateAttempt.objects.count() == 0

    def test_a_checkout_behind_the_forge_head_is_left_alone(self, repos: tuple[Path, Path], tmp_path: Path) -> None:
        origin, work = repos
        before = git(work, "rev-parse", "HEAD")
        other = tmp_path / "other-branch"
        git(tmp_path, "clone", "--branch", BRANCH, str(origin), str(other))
        commit(other, "elsewhere.txt", "pushed from elsewhere\n")
        git(other, "push", "origin", BRANCH)
        main_moves(origin, "main-only.txt", "main\n")

        assert _merge(work, git(other, "rev-parse", "HEAD")) == BranchUpdate()
        assert git(work, "rev-parse", "HEAD") == before
        assert BranchUpdateAttempt.objects.count() == 0
