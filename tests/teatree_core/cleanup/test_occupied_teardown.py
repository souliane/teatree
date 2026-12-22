"""Live claims protect actual checkouts through terminal and concurrent teardown."""

from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core.cleanup.artifact_lock import artifact_source_lock
from teatree.core.cleanup.cleanup_busy_guards import WorktreeBusyError, guard_live_worktree
from teatree.core.cleanup.cleanup_liveness import worktree_liveness
from teatree.core.cleanup.removal_proof import RemovalRefusedError
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.models import Ticket, Worktree
from teatree.core.models.worktree_occupancy import WorktreeOccupiedError, acquire, occupancy_holder
from teatree.core.runners.worktree_teardown import WorktreeTeardownRunner
from teatree.core.worktree.clone_paths import repair_stale_clone_path
from teatree.core.worktree.worktree_location import resolve_worktree_path
from tests.teatree_core.cleanup.test_real_git_integration import _RealGitWorktreeCase


class TestCanonicalCheckoutOccupancy(_RealGitWorktreeCase):
    def _fallback_with_claimed_peer(self) -> tuple[Worktree, Worktree]:
        stale = self._make_worktree(with_extras=False)
        peer_ticket = Ticket.objects.create(
            issue_url="https://example.com/issues/100",
            state=Ticket.State.MERGED,
        )
        peer = Worktree.objects.create(
            overlay=stale.overlay,
            ticket=peer_ticket,
            repo_path=stale.repo_path,
            branch=stale.branch,
            extra={"worktree_path": str(self.wt_path)},
        )
        acquire(peer, holder="cold-peer", holder_session="cold-review", lease_seconds=3600)
        assert resolve_worktree_path(self.workspace, stale) == str(self.wt_path)
        assert self.wt_path.is_dir()
        return stale, peer

    def test_terminal_liveness_reads_peer_claim_at_effective_checkout(self) -> None:
        stale, peer = self._fallback_with_claimed_peer()
        verdict = worktree_liveness(stale, wt_path=self.wt_path, fsm_terminal=True)
        assert occupancy_holder(peer) is not None
        assert verdict.active, "A live peer claim at the actual canonical checkout must keep it."
        assert "cold-peer" in verdict.reason

    def test_explicit_guard_reads_peer_claim_at_effective_checkout(self) -> None:
        stale, peer = self._fallback_with_claimed_peer()
        assert occupancy_holder(peer) is not None
        with (
            patch("teatree.core.cleanup.cleanup_busy_guards.clone_root", return_value=self.workspace),
            pytest.raises(WorktreeBusyError, match="cold-peer"),
        ):
            guard_live_worktree(stale, respect_liveness=False, force=True)

    def test_forced_real_teardown_preserves_checkout_with_live_peer_claim(self) -> None:
        stale, peer = self._fallback_with_claimed_peer()
        with (
            patch("teatree.core.cleanup.cleanup.clone_root", return_value=self.workspace),
            patch("teatree.core.cleanup.cleanup.get_overlay_for_worktree") as overlay,
            patch("teatree.core.runners.worktree_start.docker_compose_down"),
        ):
            overlay.return_value.cleanup_steps.return_value = []
            result = WorktreeTeardownRunner(stale, force=True).run()
        peer.refresh_from_db()
        assert not result.ok, "Forced teardown must refuse the occupied checkout."
        assert self.wt_path.is_dir()
        assert str(self.wt_path) in self._registered_worktrees()


class TestClaimDuringTeardown(_RealGitWorktreeCase):
    def test_the_public_artifact_lock_also_fences_a_canonical_checkout_claim(self) -> None:
        worktree = self._make_worktree(with_extras=False)
        with (
            patch.dict("os.environ", {"T3_WORKSPACE_DIR": str(self.workspace)}),
            artifact_source_lock(self.wt_path, blocking=False) as locked,
        ):
            assert locked
            with pytest.raises(WorktreeOccupiedError):
                acquire(worktree, holder="writer", holder_session="public-lock")
            worktree.refresh_from_db()
            assert occupancy_holder(worktree) is None

        with patch.dict("os.environ", {"T3_WORKSPACE_DIR": str(self.workspace)}):
            acquire(worktree, holder="writer", holder_session="public-lock")
        worktree.refresh_from_db()
        assert worktree.worktree_path == str(self.wt_path)
        assert occupancy_holder(worktree) is not None

    def test_stored_path_claim_after_actual_unlink_cannot_be_lost(self) -> None:
        self._claim_after_unlink(with_extras=True)

    def test_canonical_claim_after_actual_unlink_cannot_be_lost(self) -> None:
        self._claim_after_unlink(with_extras=False)

    def test_stale_clone_repair_cannot_erase_the_materialized_removal_fence(self) -> None:
        self._claim_after_unlink(with_extras=False, repair_snapshot=True)

    def _claim_after_unlink(self, *, with_extras: bool, repair_snapshot: bool = False) -> None:
        worktree = self._make_worktree(with_extras=with_extras)
        worktree.db_name = "disposable_test_database"
        worktree.save(update_fields=["db_name"])
        original_pk = worktree.pk
        stale_snapshot = Worktree.objects.get(pk=original_pk)
        granted = []
        refused = []

        def database_drop_boundary(*args: object, **kwargs: object) -> None:
            assert not self.wt_path.exists()
            assert Worktree.objects.filter(pk=original_pk).exists()
            if repair_snapshot:
                assert repair_stale_clone_path(self.workspace, stale_snapshot) == self.repo_main
            try:
                claim = acquire(worktree, holder="after-unlink", holder_session="independent-regression")
            except WorktreeOccupiedError:
                refused.append(True)
                return
            assert claim == occupancy_holder(Worktree.objects.get(pk=original_pk))
            granted.append(claim)

        with (
            patch.dict("os.environ", {"T3_WORKSPACE_DIR": str(self.workspace)}),
            patch("teatree.core.cleanup.cleanup.clone_root", return_value=self.workspace),
            patch("teatree.core.cleanup.cleanup.get_overlay_for_worktree", side_effect=ImproperlyConfigured),
            patch("teatree.core.cleanup.cleanup.drop_db", side_effect=database_drop_boundary) as drop,
            patch("teatree.core.runners.worktree_start.docker_compose_down"),
        ):
            WorktreeTeardownRunner(worktree, force=True).run()

        assert drop.call_count == 1
        if granted:
            assert Worktree.objects.filter(pk=original_pk).exists()
            assert self.wt_path.is_dir()
        else:
            assert refused == [True]

    def test_an_absent_preprovision_checkout_remains_claimable(self) -> None:
        worktree = self._make_worktree(with_extras=False)
        worktree.repo_path = "not-provisioned"
        worktree.save(update_fields=["repo_path"])
        absent = self.workspace / self.branch / "not-provisioned"
        assert not absent.exists()

        with patch.dict("os.environ", {"T3_WORKSPACE_DIR": str(self.workspace)}):
            claimed = acquire(worktree, holder="provisioner", holder_session="manual-provisioning")

        assert claimed.holder == "provisioner"
        assert occupancy_holder(worktree) == claimed
        assert not absent.exists()

    def test_unclaimed_control_removes_the_real_checkout(self) -> None:
        worktree = self._make_worktree(with_extras=True)
        with patch("teatree.core.cleanup.removal_proof.find_open_pr_for_branch", return_value=PrProbe.none()):
            self._cleanup(worktree)
        assert not self.wt_path.exists()

    def test_claim_acquired_after_final_proof_keeps_the_real_checkout(self) -> None:
        self._claim_during_teardown(with_extras=True)

    def test_canonical_claim_without_a_stored_path_uses_the_same_fence(self) -> None:
        self._claim_during_teardown(with_extras=False)

    def _claim_during_teardown(self, *, with_extras: bool) -> None:
        self.enterContext(patch.dict("os.environ", {"T3_WORKSPACE_DIR": str(self.workspace)}))
        worktree = self._make_worktree(with_extras=with_extras)
        original_pk = worktree.pk
        acquired = []
        refused = []

        def writer_claims_during_docker(*args: object, **kwargs: object) -> None:
            try:
                acquire(worktree, holder="late-writer", holder_session="cold-security-review", lease_seconds=3600)
            except WorktreeOccupiedError:
                refused.append(original_pk)
                return
            live = Worktree.objects.get(pk=worktree.pk)
            assert occupancy_holder(live) is not None
            acquired.append(live.pk)
            (self.wt_path / "uncommitted-work.txt").write_text("work acquired during cleanup\n", encoding="utf-8")

        with (
            patch("teatree.core.cleanup.removal_proof.find_open_pr_for_branch", return_value=PrProbe.none()),
            patch("teatree.core.runners.worktree_start.docker_compose_down", side_effect=writer_claims_during_docker),
        ):
            try:
                self._cleanup(worktree)
            except (WorktreeBusyError, RemovalRefusedError):
                assert acquired == [original_pk]

        if refused:
            assert refused == [original_pk]
            assert acquired == []
            return
        assert acquired == [original_pk]
        assert self.wt_path.exists(), "cleanup deleted a checkout after a real live occupancy claim succeeded"
        assert (self.wt_path / "uncommitted-work.txt").read_text(encoding="utf-8") == "work acquired during cleanup\n"
