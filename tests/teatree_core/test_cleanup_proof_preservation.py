import pytest

from teatree.core.cleanup.cleanup import cleanup_worktree
from teatree.core.cleanup.orphan_worktrees import reap_orphan_raw_worktrees
from teatree.core.management.commands._workspace.cleanup import _prune_gone_worktree, _prune_squash_merged
from teatree.core.runners.provision import _reconcile_leftover_worktree
from teatree.core.worktree.ticket_workspace_repair import _move_one
from tests._cleanup_proof_kit import Checkout, Scene, plant_index_only_change

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

ENTRY_POINTS = ("cleanup", "reaper", "squash", "gone", "orphan", "provision", "repair")
FIXTURES = ("modified", "MM", "AD", "untracked", "ignored", "unpushed")


def _plant(checkout: Checkout, fixture: str) -> None:
    if fixture == "modified":
        checkout.write("base.txt", "only copy\n")
    elif fixture in {"MM", "AD"}:
        plant_index_only_change(checkout, fixture)
    elif fixture == "untracked":
        checkout.write("scratch.txt", "only copy\n")
    elif fixture == "ignored":
        checkout.write("notes.local", "only copy\n")
    else:
        checkout.commit("later.txt", "only copy\n", "feat: later")


def _reason_marker(entry_point: str, fixture: str) -> str:
    if fixture == "ignored":
        marker = "notes.local"
    elif entry_point == "provision":
        marker = "carries work"
    elif entry_point == "orphan" and fixture != "unpushed":
        marker = "uncommitted"
    elif fixture == "unpushed":
        if entry_point == "repair":
            marker = "detached"
        elif entry_point == "orphan":
            marker = "unpushed"
        else:
            marker = "commit"
    else:
        marker = {
            "modified": "base.txt",
            "MM": "base.txt",
            "AD": "staged-new.txt",
            "untracked": "scratch.txt",
        }[fixture]
    return marker


def _kept(scene: Scene, entry_point: str, fixture: str, caplog: pytest.LogCaptureFixture) -> tuple[bool, str]:
    checkout = scene.checkout(push=True)
    if entry_point in {"squash", "gone"}:
        scene.repo().squash_merge("feat")
        scene.repo().fetch()
    if entry_point == "repair" and fixture == "unpushed":
        checkout.git("switch", "--detach")
    _plant(checkout, fixture)
    clone = str(scene.repo().clone)
    evidence = ""
    if entry_point == "cleanup":
        row = scene.track(checkout)
        try:
            cleanup_worktree(row, force=True)
        except RuntimeError as exc:
            evidence = str(exc)
    elif entry_point == "reaper":
        scene.track(checkout)
        evidence = scene.reap(checkout).label
    elif entry_point == "squash":
        evidence = _prune_squash_merged(
            clone, "feat", {"feat": str(checkout.path)}, remote_ref_was_present=True, dry_run=False
        )
    elif entry_point == "gone":
        evidence = _prune_gone_worktree(clone, "feat", str(checkout.path))
    elif entry_point == "orphan":
        scene.work_from()
        evidence = "\n".join(reap_orphan_raw_worktrees(scene.workspace))
    elif entry_point == "provision":
        scene.repo().delete_remote_branch("feat")
        caplog.clear()
        _reconcile_leftover_worktree(scene.repo().clone, checkout.path, "replacement", ticket_id=None)
        evidence = caplog.text
    else:
        destination = scene.workspace / "canonical" / "myrepo"
        destination.parent.mkdir()
        evidence = _move_one(scene.track(checkout), destination) or ""
    return checkout.path.is_dir(), evidence


class TestCleanupProofPreservation:
    @pytest.mark.parametrize("entry_point", ENTRY_POINTS)
    @pytest.mark.parametrize("fixture", FIXTURES)
    def test_unshipped_work_preservation_matrix(
        self, scene: Scene, entry_point: str, fixture: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        kept, evidence = _kept(scene, entry_point, fixture, caplog)
        assert kept is True
        assert _reason_marker(entry_point, fixture).lower() in evidence.lower()
