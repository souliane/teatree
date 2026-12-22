from pathlib import Path

import pytest

from teatree.core.cleanup.cleanup import cleanup_worktree
from teatree.core.cleanup.orphan_worktrees import reap_orphan_raw_worktrees
from teatree.core.management.commands._workspace.cleanup import _prune_gone_worktree, _prune_squash_merged
from teatree.core.models import Worktree
from teatree.core.models.worktree_occupancy import acquire
from tests._cleanup_proof_kit import Scene, plant_index_only_change

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _prune_squash(scene: Scene, branch: str, wt_path: Path | None, *, dry_run: bool = False) -> str:
    mapping = {branch: str(wt_path)} if wt_path else {}
    return _prune_squash_merged(str(scene.repo().clone), branch, mapping, remote_ref_was_present=True, dry_run=dry_run)


class TestPruningASquashMergedBranch:
    def test_a_tracked_edit_with_an_exact_debris_name_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write(".claude-prompt", "committed\n")
        checkout.git("add", "-f", ".claude-prompt")
        checkout.git("commit", "-q", "-m", "feat: add prompt")
        checkout.push()
        scene.repo().squash_merge("feat")
        scene.repo().fetch()
        checkout.write(".claude-prompt", "only copy\n")

        line = _prune_squash(scene, "feat", checkout.path)

        assert (checkout.path / ".claude-prompt").read_text(encoding="utf-8") == "only copy\n"
        assert not line.startswith("Pruned")

    @pytest.mark.parametrize("state", ["MM", "AD"])
    def test_index_only_work_keeps_the_checkout(self, scene: Scene, state: str) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()
        path, _content = plant_index_only_change(checkout, state)

        line = _prune_squash(scene, "feat", checkout.path)

        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()
        assert path in line
        assert not line.startswith("Pruned")

    def test_a_dirty_linked_worktree_is_left_intact(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().squash_merge("feat", delete_branch=False)
        scene.repo().fetch()
        checkout.write("base.txt", "edited\n")
        checkout.write("scratch.txt", "untracked\n")

        line = _prune_squash(scene, "feat", checkout.path)

        assert checkout.path.is_dir()
        assert (checkout.path / "base.txt").read_text(encoding="utf-8") == "edited\n"
        assert (checkout.path / "scratch.txt").read_text(encoding="utf-8") == "untracked\n"
        assert checkout.branch_ref_exists()
        assert str(checkout.path) in line
        assert not line.startswith("Pruned")

    def test_a_clean_landed_worktree_is_removed_and_named(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()

        line = _prune_squash(scene, "feat", checkout.path)

        assert line.startswith("Pruned squash-merged branch")
        assert str(checkout.path) in line
        assert not checkout.path.exists()
        assert not checkout.branch_ref_exists()

    @pytest.mark.parametrize("dry_run", [False, True], ids=["live", "dry-run"])
    def test_a_live_occupancy_lease_keeps_a_clean_landed_checkout(self, scene: Scene, *, dry_run: bool) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()
        acquire(scene.track(checkout), holder="manual-integration", holder_session="attended", lease_seconds=3600)

        line = _prune_squash(scene, "feat", checkout.path, dry_run=dry_run)

        assert "occupied" in line
        assert "manual-integration" in line
        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()

    def test_the_dry_run_names_the_worktree_or_says_there_is_none(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()

        assert str(checkout.path) in _prune_squash(scene, "feat", checkout.path, dry_run=True)
        assert "[checkout:" not in _prune_squash(scene, "feat", None, dry_run=True)
        assert checkout.path.is_dir()

    def test_a_branch_the_remote_no_longer_holds_and_the_default_does_not_contain_is_kept(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.repo().delete_remote_branch("feat")

        line = _prune_squash(scene, "feat", checkout.path)

        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()
        assert not line.startswith("Pruned")

    def test_an_in_flight_zero_commit_checkout_is_kept(self, scene: Scene) -> None:
        checkout = scene.checkout(commits=0)
        scene.track(checkout, state="work_started")

        line = _prune_squash(scene, "feat", checkout.path)

        assert not line.startswith("Pruned")
        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()


class TestPruningAGoneRemoteWorktree:
    def _gone(self, scene: Scene):
        checkout = scene.checkout(push=True)
        scene.repo().squash_merge("feat")
        scene.repo().fetch()
        return checkout

    def _prune(self, scene: Scene, checkout, *, dry_run: bool = False) -> str:
        return _prune_gone_worktree(str(scene.repo().clone), "feat", str(checkout.path), dry_run=dry_run)

    def test_a_clean_worktree_goes_and_the_branch_stays(self, scene: Scene) -> None:
        checkout = self._gone(scene)

        line = self._prune(scene, checkout)

        assert line.startswith("Removed gone-remote worktree")
        assert str(checkout.path) in line
        assert not checkout.path.exists()
        assert checkout.branch_ref_exists()

    def test_a_non_regenerable_ignored_file_keeps_it(self, scene: Scene) -> None:
        checkout = self._gone(scene)
        checkout.write("notes.local", "only copy\n")

        line = self._prune(scene, checkout)

        assert (checkout.path / "notes.local").is_file()
        assert str(checkout.path) in line
        assert not line.startswith("Removed")

    def test_the_dry_run_names_the_worktree(self, scene: Scene) -> None:
        checkout = self._gone(scene)

        assert str(checkout.path) in self._prune(scene, checkout, dry_run=True)
        assert checkout.path.is_dir()

    def test_unpushed_work_keeps_it(self, scene: Scene) -> None:
        """Positive control: a gone-remote prune keeps a later local commit."""
        checkout = self._gone(scene)
        checkout.commit("later.txt", "later\n", "feat: later")

        line = self._prune(scene, checkout)

        assert checkout.path.is_dir()
        assert not line.startswith("Removed")

    def test_vendored_porcelain_keeps_a_modified_tracked_generated_file(self, scene: Scene) -> None:
        checkout = scene.checkout()
        checkout.write(".envrc", "generated before\n")
        checkout.git("add", "-f", ".envrc")
        checkout.git("commit", "-q", "-m", "test: track generated file")
        checkout.push()
        scene.repo().squash_merge("feat")
        scene.repo().fetch()
        checkout.write(".envrc", "generated after\n")

        line = self._prune(scene, checkout)

        assert checkout.path.is_dir()
        assert not line.startswith("Removed")

    @pytest.mark.parametrize("state", ["MM", "AD"])
    def test_index_only_work_keeps_it(self, scene: Scene, state: str) -> None:
        checkout = self._gone(scene)
        _path, _content = plant_index_only_change(checkout, state)

        line = self._prune(scene, checkout)

        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()
        assert not line.startswith("Removed")


class TestReapingAnOrphanedRawWorktree:
    def test_a_non_regenerable_ignored_file_keeps_it(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        checkout.write("notes.local", "only copy\n")
        scene.work_from()

        lines = reap_orphan_raw_worktrees(scene.workspace)

        assert any(line.startswith("KEPT orphan") and str(checkout.path) in line for line in lines)
        assert (checkout.path / "notes.local").is_file()

    def test_a_shipped_orphan_is_reaped(self, scene: Scene) -> None:
        """Positive control: an orphan whose tip is live on a remote is removable."""
        checkout = scene.checkout(push=True)
        scene.work_from()

        lines = reap_orphan_raw_worktrees(scene.workspace)

        assert any(line.startswith("Reaped orphan") and str(checkout.path) in line for line in lines)
        assert not checkout.path.exists()

    def test_a_remote_branch_deleted_without_a_merge_keeps_it(self, scene: Scene) -> None:
        """Positive control: an orphan with no live remote copy is retained."""
        checkout = scene.checkout(push=True)
        scene.repo().delete_remote_branch("feat")
        scene.work_from()

        lines = reap_orphan_raw_worktrees(scene.workspace)

        assert any(line.startswith("KEPT orphan") for line in lines)

        assert checkout.path.is_dir()
        assert checkout.branch_ref_exists()


class TestOneUnprovenCheckoutAtEveryRemovalEntryPoint:
    def test_each_of_the_five_refuses_it(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        checkout.write("notes.local", "only copy\n")
        clone = str(scene.repo().clone)

        with pytest.raises(RuntimeError, match=r"notes\.local"):
            cleanup_worktree(row, force=True)
        assert Worktree.objects.filter(pk=row.pk).exists()

        assert scene.reap(checkout).action == "kept"
        assert not _prune_squash(scene, "feat", checkout.path).startswith("Pruned")
        assert not _prune_gone_worktree(clone, "feat", str(checkout.path)).startswith("Removed")

        row.delete()
        scene.work_from()
        assert any(line.startswith("KEPT orphan") for line in reap_orphan_raw_worktrees(scene.workspace))

        assert (checkout.path / "notes.local").is_file()
        assert checkout.branch_ref_exists()
