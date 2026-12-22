"""Each checkout-removal patch asks the overlay's hook, and runs the vendored code when there is none."""

import shutil
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.cleanup_proof.removal_verdict import Verdict
from teatree.core.cleanup.removal_proof import removal_refusal
from teatree.core.cleanup.unshipped_work import UnshippedWork, _capture, capture_unshipped_work
from teatree.core.cleanup.working_tree_dirt import working_tree_dirt
from teatree.core.management.commands._workspace.cleanup import _prune_squash_merged
from teatree.core.models import UnshippedWorkRecord
from teatree.core.overlay_loader import get_overlay
from teatree.core.runners.provision import _reconcile_leftover_worktree
from teatree.core.worktree.ticket_workspace_repair import _move_one
from tests._cleanup_proof_kit import Checkout, Scene, run_git

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

REASON = "the proof keeps it"
REMOVE, MOVE, FILES, ROW, PRUNE = (f"{REASON} ({kind})" for kind in ("remove", "move", "files", "row", "prune"))
UNREADABLE = "the overlay registry is unreadable, so the removal proof cannot be judged"


class RefusingProof:
    def __init__(self) -> None:
        self.probed: list[Path] = []

    def probe(self, checkout: Path) -> UnshippedWork:
        self.probed.append(checkout)
        return UnshippedWork()

    def removal_refusal(self, *_args: object, **_kwargs: object) -> str:
        return REMOVE

    def relocation_refusal(self, *_args: object) -> str:
        return MOVE

    def working_files(self, _checkout: Path) -> Verdict:
        return Verdict(reasons=(FILES,), proven=False)

    def row_refusal(self, *_args: object) -> str:
        return ROW

    def prune_refusal(self, *_args: object, **_kwargs: object) -> str:
        return PRUNE

    def provisioning_refusal(self, _clone: Path, _checkout: Path, branch: str | None) -> str:
        return f"{REASON} (provision {branch})"


@pytest.fixture
def refusing(monkeypatch: pytest.MonkeyPatch) -> RefusingProof:
    proof = RefusingProof()
    monkeypatch.setattr(get_overlay("t3-teatree"), "cleanup_proof", proof)
    return proof


class RowRefusingProof(RefusingProof):
    def working_files(self, _checkout: Path) -> Verdict:
        return Verdict(reasons=(), proven=True)


@pytest.fixture
def row_refusing(monkeypatch: pytest.MonkeyPatch) -> RowRefusingProof:
    proof = RowRefusingProof()
    monkeypatch.setattr(get_overlay("t3-teatree"), "cleanup_proof", proof)
    return proof


@pytest.fixture
def no_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_overlay("t3-teatree"), "cleanup_proof", None)


def _prune_squash(scene: Scene, checkout_path: Path) -> str:
    scene.repo().squash_merge("feat")
    scene.repo().fetch()
    return _prune_squash_merged(
        str(scene.repo().clone), "feat", {"feat": str(checkout_path)}, remote_ref_was_present=True, dry_run=False
    )


def _empty_slot(scene: Scene) -> Path:
    slot = scene.workspace / "replacement" / "myrepo"
    slot.mkdir(parents=True)
    return slot


def _relocation(scene: Scene, around: AbstractContextManager[object] | None = None) -> tuple[Path, str | None]:
    checkout = scene.checkout(push=True)
    row = scene.track(checkout)
    destination = scene.workspace / "canonical" / "myrepo"
    destination.parent.mkdir()
    with around or nullcontext():
        return checkout.path, _move_one(row, destination)


@pytest.mark.usefixtures("refusing")
class TestTheHookAnswersEachRemovalPath:
    def test_the_salvage_capture_holds_what_the_hook_probed(self, scene: Scene, refusing: RefusingProof) -> None:
        checkout = scene.checkout()

        assert _capture(checkout.path, "feat", "t3-teatree", scene.root / "salvage") is None
        assert refusing.probed == [checkout.path]

    def test_a_row_removal_and_a_row_relocation_report_the_hooks_reasons(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        clone = scene.repo().clone

        assert removal_refusal(checkout.path, clone=clone, row=row) == f"{checkout.path}: not proven shipped — {REMOVE}"
        assert (
            removal_refusal(checkout.path, clone=clone, row=row, operation="move")
            == f"{checkout.path}: not proven shipped — {MOVE}"
        )

    def test_the_squash_merged_prune_skips_what_the_hook_refuses(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)

        assert _prune_squash(scene, checkout.path) == f"SKIPPED 'feat': {PRUNE} — keeping {checkout.path}"
        assert checkout.path.is_dir()

    def test_provisioning_keeps_a_leftover_checkout_the_hook_refuses(self, scene: Scene, caplog) -> None:
        checkout = scene.checkout("leftover", push=True)

        assert _reconcile_leftover_worktree(scene.repo().clone, checkout.path, "replacement", ticket_id=None) is None
        assert checkout.path.is_dir()
        assert f"{REASON} (provision leftover)" in caplog.text

    def test_provisioning_keeps_a_slot_the_hook_refuses(self, scene: Scene, caplog) -> None:
        slot = _empty_slot(scene)

        assert _reconcile_leftover_worktree(scene.repo().clone, slot, "replacement", ticket_id=None) is None
        assert slot.is_dir()
        assert f"{REASON} (provision replacement)" in caplog.text

    def test_workspace_repair_leaves_a_checkout_the_hook_refuses_to_relocate(self, scene: Scene) -> None:
        old_path, error = _relocation(scene)

        assert error == f"myrepo: refused to relocate {old_path}: {MOVE}"
        assert old_path.is_dir()

    def test_the_working_tree_dirt_is_the_hooks_verdict(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)

        dirt = working_tree_dirt(str(checkout.path), None)

        assert (dirt.reasons, dirt.proven) == ((FILES,), False)


def _row_with_a_hollow_checkout(scene: Scene, branch: str = "gone") -> Checkout:
    checkout = scene.checkout(branch, push=True)
    scene.track(checkout)
    shutil.rmtree(checkout.path)
    run_git(scene.repo().clone, "worktree", "prune")
    checkout.path.mkdir()
    return checkout


def _analysis_finds_nothing_to_keep() -> AbstractContextManager[object]:
    """The vendored analysis keeps a row on its own once the registry is unreadable, which would mask the reaper's own site."""
    return patch(
        "teatree.core.worktree.worktree_done.analyze_worktree_changes",
        return_value=SimpleNamespace(proven_redundant=True, kept_reasons=()),
    )


@pytest.mark.usefixtures("row_refusing")
class TestTheDoneReaperAsksTheHooksRowProof:
    def test_it_keeps_a_row_whose_checkout_is_live(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)

        outcome = scene.reap(checkout)

        assert (outcome.action, outcome.label) == ("kept", f"KEPT 'feat': done (ticket-state:merged) but {ROW}")
        assert checkout.path.is_dir()

    def test_it_keeps_a_row_whose_checkout_is_hollow(self, scene: Scene) -> None:
        checkout = _row_with_a_hollow_checkout(scene, "feat")

        outcome = scene.reap(checkout)

        assert (outcome.action, outcome.label) == ("kept", f"KEPT 'feat': {ROW}")


def _done_row_with_an_open_merge_request(scene: Scene) -> tuple[Scene, Checkout]:
    checkout = scene.checkout(push=True)
    scene.track(checkout)
    scene.forge.open_mr(scene.repo(), "feat")
    return scene, checkout


def _relocation_with_an_untracked_file(scene: Scene) -> tuple[Path, str | None]:
    checkout = scene.checkout(push=True)
    checkout.write("untracked.txt")
    destination = scene.workspace / "canonical" / "myrepo"
    destination.parent.mkdir()
    return checkout.path, _move_one(scene.track(checkout), destination)


class TestTheOverlaysOwnHookAnswers:
    def test_a_done_row_with_an_open_merge_request_is_kept(self, scene: Scene) -> None:
        scene, checkout = _done_row_with_an_open_merge_request(scene)

        assert (scene.reap(checkout).action, checkout.path.is_dir()) == ("kept", True)

    def test_workspace_repair_refuses_to_relocate_a_checkout_with_an_untracked_file(self, scene: Scene) -> None:
        old_path, error = _relocation_with_an_untracked_file(scene)

        assert error is not None
        assert old_path.is_dir()


@pytest.mark.usefixtures("no_hook")
class TestWithNoHookTheVendoredCodeRuns:
    def test_the_salvage_capture_probes_the_checkout_itself(self, scene: Scene) -> None:
        checkout = scene.checkout()

        assert _capture(checkout.path, "feat", "t3-teatree", scene.root / "salvage") is not None

    def test_a_shipped_row_has_no_removal_refusal(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)

        assert removal_refusal(checkout.path, clone=scene.repo().clone, row=row) == ""

    def test_the_done_reaper_wipes_a_shipped_row(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        scene.track(checkout)

        assert scene.reap(checkout).action == "wiped"

    def test_the_squash_merged_prune_removes_the_landed_worktree(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)

        assert _prune_squash(scene, checkout.path).startswith("Pruned squash-merged branch")

    def test_provisioning_clears_a_clean_leftover_and_an_empty_slot(self, scene: Scene) -> None:
        checkout = scene.checkout("leftover", push=True)
        slot = _empty_slot(scene)

        assert _reconcile_leftover_worktree(scene.repo().clone, checkout.path, "replacement", ticket_id=None) == ""
        assert _reconcile_leftover_worktree(scene.repo().clone, slot, "replacement", ticket_id=None) == ""
        assert not slot.exists()

    def test_workspace_repair_relocates_the_checkout(self, scene: Scene) -> None:
        old_path, error = _relocation(scene)

        assert error is None
        assert not old_path.exists()

    def test_a_clean_working_tree_has_no_dirt(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)

        dirt = working_tree_dirt(str(checkout.path), None)

        assert (dirt.reasons, dirt.proven) == ((), True)

    def test_the_done_reaper_wipes_a_row_with_an_open_merge_request(self, scene: Scene) -> None:
        scene, checkout = _done_row_with_an_open_merge_request(scene)

        assert scene.reap(checkout).action == "wiped"

    def test_workspace_repair_relocates_a_checkout_with_an_untracked_file(self, scene: Scene) -> None:
        old_path, error = _relocation_with_an_untracked_file(scene)

        assert error is None
        assert not old_path.exists()


def unreadable_registry():
    return patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken"))


class TestAnUnreadableOverlayRegistryProvesNothingAndRemovesNothing:
    def test_the_salvage_capture_is_not_made_on_the_vendored_probe(self, scene: Scene) -> None:
        checkout = scene.checkout()

        with unreadable_registry():
            with pytest.raises(ImproperlyConfigured):
                _capture(checkout.path, "feat", "t3-teatree", scene.root / "salvage")
            assert capture_unshipped_work(checkout.path, branch="feat", artifact_root=scene.root / "salvage") is None
        assert not UnshippedWorkRecord.objects.exists()

    def test_a_row_removal_and_a_row_relocation_are_refused(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)
        row = scene.track(checkout)
        clone = scene.repo().clone

        with unreadable_registry():
            refusals = [
                removal_refusal(checkout.path, clone=clone, row=row, operation=operation)
                for operation in ("remove", "move")
            ]

        assert refusals == [f"{checkout.path}: not proven shipped — {UNREADABLE}"] * 2

    def test_the_done_reaper_keeps_a_live_row_and_a_row_whose_checkout_is_hollow(self, scene: Scene) -> None:
        live = scene.checkout("live", push=True)
        scene.track(live)
        gone = _row_with_a_hollow_checkout(scene)

        with unreadable_registry(), _analysis_finds_nothing_to_keep():
            outcomes = [scene.reap(live), scene.reap(gone)]

        assert [outcome.action for outcome in outcomes] == ["kept", "kept"]
        assert outcomes[0].label == f"KEPT 'live': done (ticket-state:merged) but {UNREADABLE}"
        assert outcomes[1].label == f"KEPT 'gone': {UNREADABLE}"
        assert live.path.is_dir()

    def test_the_squash_merged_prune_skips_the_branch_and_keeps_the_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)

        with unreadable_registry():
            skipped = _prune_squash(scene, checkout.path)

        assert skipped == f"SKIPPED 'feat': {UNREADABLE} — keeping {checkout.path}"
        assert checkout.path.is_dir()

    def test_provisioning_keeps_a_leftover_checkout_and_a_slot(self, scene: Scene, caplog) -> None:
        checkout = scene.checkout("leftover", push=True)
        slot = _empty_slot(scene)
        clone = scene.repo().clone

        with unreadable_registry():
            answers = [
                _reconcile_leftover_worktree(clone, checkout.path, "replacement", ticket_id=None),
                _reconcile_leftover_worktree(clone, slot, "replacement", ticket_id=None),
            ]

        assert answers == [None, None]
        assert checkout.path.is_dir()
        assert slot.is_dir()
        assert f"at {checkout.path}: {UNREADABLE}" in caplog.text
        assert f"at {slot}: {UNREADABLE}" in caplog.text

    def test_provisioning_that_removes_nothing_does_not_need_the_registry(self, scene: Scene) -> None:
        free = scene.workspace / "free"

        with unreadable_registry():
            answer = _reconcile_leftover_worktree(scene.repo().clone, free, "replacement", ticket_id=None)

        assert answer == ""

    def test_workspace_repair_leaves_the_checkout_where_it_is(self, scene: Scene) -> None:
        old_path, error = _relocation(scene, unreadable_registry())

        assert error == f"myrepo: refused to relocate {old_path}: {UNREADABLE}"
        assert old_path.is_dir()

    def test_the_working_tree_dirt_is_unproven(self, scene: Scene) -> None:
        checkout = scene.checkout(push=True)

        with unreadable_registry():
            dirt = working_tree_dirt(str(checkout.path), None)

        assert (dirt.reasons, dirt.proven) == ((UNREADABLE,), False)
