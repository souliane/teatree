"""Real-git integration for orphaned RAW worktree reaping.

A sub-agent's bare ``git worktree add`` leaves a worktree with NO teatree
``Worktree`` row. ``clean-all``'s row-driven reaper never touches it, so it
accumulates (a real host reached 183). These tests drive
:func:`reap_orphan_raw_worktrees` against a real ``git worktree`` under
``tmp_path`` and prove BOTH directions: an orphan whose work is on a remote (or
detached with nothing unique) is reaped; an orphan with unpushed unique work (or
uncommitted changes) is KEPT — the data-loss guard, never destroyed. Salvage
to a PR stays a separate explicit action; what the pass does add is a read-only
capture of whatever the orphan holds, so a kept one is observable.
"""

import time
from pathlib import Path
from unittest.mock import patch

from django.db import OperationalError

from teatree.core.cleanup import orphan_worktrees as ws_orphans
from teatree.core.cleanup.checkout_registry import raw_worktree_paths
from teatree.core.cleanup.orphan_checkouts import db_tracked_worktree_paths, orphan_is_dirty
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.cleanup.unshipped_work import bundle_path
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.models import Ticket, UnshippedWorkRecord, Worktree
from teatree.core.models.worktree_occupancy import WorktreeOccupiedError, acquire, occupancy_holder
from tests.teatree_core.cleanup._shared import _run_git
from tests.teatree_core.orphan_fixture import OrphanWorktreeFixture


class TestRawWorktreeDiscovery(OrphanWorktreeFixture):
    def test_lists_linked_worktrees_excluding_the_main_checkout(self) -> None:
        wt_path = self._add_orphan("feat-a")
        worktrees = raw_worktree_paths(str(self.repo_main))
        assert str(self.repo_main) not in {str(Path(p)) for p in worktrees}
        assert str(wt_path) in worktrees
        assert worktrees[str(wt_path)] == "feat-a"

    def test_detached_worktree_records_head(self) -> None:
        wt_path = self._add_orphan("detached-x", detach=True)
        worktrees = raw_worktree_paths(str(self.repo_main))
        assert worktrees[str(wt_path)] == "HEAD"

    def test_db_tracked_paths_are_absolute(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/1", state=Ticket.State.REVIEW_REQUESTED)
        Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="myrepo",
            branch="tracked",
            extra={"worktree_path": str(self.workspace / "tracked" / "myrepo")},
        )
        assert str((self.workspace / "tracked" / "myrepo").resolve()) in db_tracked_worktree_paths()


class TestReapsMergedOrphan(OrphanWorktreeFixture):
    def test_orphan_whose_work_is_on_remote_is_reaped(self) -> None:
        """A branch fully pushed to origin has no unique work — safe to reap."""
        wt_path = self._add_orphan("synced-feat", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "synced-feat", cwd=wt_path)

        results = self._reap()

        assert not wt_path.exists(), "synced orphan worktree survived"
        assert str(wt_path) not in self._registered_paths()
        assert any("Reaped orphan worktree (work already on remote)" in line for line in results)

    def test_detached_orphan_with_no_unique_commit_is_reaped(self) -> None:
        wt_path = self._add_orphan("detach-clean", detach=True)
        results = self._reap()
        assert not wt_path.exists()
        assert any("Reaped orphan worktree" in line for line in results)

    def test_dry_run_previews_the_reap_without_removing(self) -> None:
        # A reapable orphan is PREVIEWED, prefixed WOULD, and left on disk.
        wt_path = self._add_orphan("synced-preview", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "synced-preview", cwd=wt_path)

        results = self._reap(dry_run=True)

        assert wt_path.exists(), "dry-run must not remove the orphan worktree"
        assert str(wt_path) in self._registered_paths()
        assert any(line.startswith("WOULD Reap orphan worktree") and "synced-preview" in line for line in results)


class TestTheUnattendedPassWaitsOutTheIdleWindow(OrphanWorktreeFixture):
    def test_a_pushed_clean_orphan_goes_only_once_it_has_sat_idle_past_the_window(self) -> None:
        wt_path = self._add_orphan("idle-feat", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "idle-feat", cwd=wt_path)

        fresh = self._reap(idle_days=2)
        assert wt_path.exists(), fresh
        with patch.object(ws_orphans.time, "time", return_value=time.time() + 3 * 86400):
            aged = self._reap(idle_days=2)

        assert not wt_path.exists()
        assert any("Reaped orphan worktree" in line for line in aged)

    def test_an_idle_pushed_orphan_a_live_process_works_in_is_kept(self) -> None:
        wt_path = self._add_orphan("idle-held", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "idle-held", cwd=wt_path)
        held = ProcessTable(paths=frozenset({wt_path / "src"}), source="/host-proc")
        nobody = ProcessTable(paths=frozenset(), source="/host-proc")

        with patch.object(ws_orphans.time, "time", return_value=time.time() + 3 * 86400):
            kept = self._reap(idle_days=2, process_table=held)
            assert (wt_path / "f.txt").exists(), kept
            reaped = self._reap(idle_days=2, process_table=nobody)

        assert any("a live process is working in it" in line for line in kept)
        assert not wt_path.exists(), reaped

    def test_an_idle_orphan_with_work_on_no_remote_is_kept(self) -> None:
        wt_path = self._add_orphan("idle-unpushed", files={"f.txt": "hi"})

        with patch.object(ws_orphans.time, "time", return_value=time.time() + 3 * 86400):
            results = self._reap(idle_days=2)

        assert (wt_path / "f.txt").exists()
        assert any("KEPT orphan" in line for line in results)


class TestKeepsUnpushedOrphan(OrphanWorktreeFixture):
    def test_ignored_file_is_kept_and_named(self) -> None:
        wt_path = self._add_orphan("ignored-notes")
        (self.repo_main / ".git" / "info" / "exclude").write_text("notes.local\n", encoding="utf-8")
        (wt_path / "notes.local").write_text("retain\n", encoding="utf-8")

        results = self._reap()

        assert any("KEPT orphan" in line and "notes.local" in line for line in results)
        assert (wt_path / "notes.local").read_text(encoding="utf-8") == "retain\n"

    def test_open_merge_request_keeps_pushed_orphan(self) -> None:
        wt_path = self._add_orphan("open-review")
        _run_git("push", "-q", "origin", "open-review", cwd=wt_path)

        with patch("teatree.core.cleanup.removal_proof.find_open_pr_for_branch", return_value=PrProbe.found("url")):
            results = self._reap()

        assert any("KEPT orphan" in line and "open merge request" in line for line in results)
        assert wt_path.is_dir()

    def test_unpushed_orphan_is_kept_by_default(self) -> None:
        """The 183-accumulation case: unpushed unique work is KEPT (data-loss guard), never snapshot."""
        wt_path = self._add_orphan("unpushed-feat", files={"new.txt": "secret work"})

        results = self._reap()

        assert wt_path.exists(), "unpushed orphan must NOT be reaped — it carries unique work"
        assert str(wt_path) in self._registered_paths()
        assert any("KEPT orphan" in line and "unpushed-feat" in line for line in results)

    def test_dirty_orphan_is_always_kept(self) -> None:
        """A live worktree with uncommitted changes is never reaped."""
        wt_path = self._add_orphan("dirty-feat")
        (wt_path / "wip.txt").write_text("mid-task edit")  # uncommitted

        results = self._reap()

        assert wt_path.exists(), "dirty orphan must never be reaped"
        assert any("uncommitted changes" in line for line in results)


class TestKeepsAnOrphanAVenvImportsThrough(OrphanWorktreeFixture):
    def test_a_synced_orphan_the_clone_venv_names_is_kept(self) -> None:
        wt_path = self._add_orphan("synced-feat", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "synced-feat", cwd=wt_path)
        site = self.repo_main / ".venv" / "lib" / "python3.13" / "site-packages"
        site.mkdir(parents=True)
        (site / "wt_probe.pth").write_text(f"{wt_path / 'src'}\n", encoding="utf-8")

        with patch.dict("os.environ", {"UV_TOOL_DIR": str(self.workspace / "no-tools")}):
            results = self._reap()

        assert wt_path.exists()
        assert any("KEPT orphan" in line and "wt_probe.pth" in line for line in results), results


class TestReapsSquashMergedOrphan(OrphanWorktreeFixture):
    def test_squash_merged_orphan_with_deleted_remote_branch_is_reaped_under_keep(self) -> None:
        """A single-commit branch squash-merged into main, its remote branch deleted on merge.

        The dominant teatree case. ``--not --remotes`` still reports the commit (the squash
        produced a NEW SHA), but ``is_squash_merged`` (patch-id ``git cherry``) sees the work
        captured upstream — so the orphan is recoverable and REAPED, not kept.
        """
        wt_path = self._add_orphan("squashed-feat", files={"feature.txt": "the feature"})

        # Squash the branch's single commit into main with a new SHA, push, and delete
        # the remote branch — exactly what a forge squash-merge leaves behind.
        _run_git("checkout", "-q", "main", cwd=self.repo_main)
        _run_git("merge", "-q", "--squash", "squashed-feat", cwd=self.repo_main)
        _run_git("commit", "-q", "-m", "squash: the feature (#1)", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)

        results = self._reap()

        assert not wt_path.exists(), "squash-merged orphan survived despite work being on main"
        assert str(wt_path) not in self._registered_paths()
        assert any("Reaped orphan worktree (work already on remote)" in line for line in results), results


class TestTrackedWorktreeNeverReapedAsOrphan(OrphanWorktreeFixture):
    def test_db_tracked_worktree_is_excluded_from_orphan_reaping(self) -> None:
        """A worktree WITH a DB row is not an orphan — the row-driven reaper owns it."""
        wt_path = self._add_orphan("tracked-feat", files={"t.txt": "tracked work"})
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/7", state=Ticket.State.REVIEW_REQUESTED)
        Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="myrepo",
            branch="tracked-feat",
            extra={"worktree_path": str(wt_path), "clone_path": str(self.repo_main)},
        )

        results = self._reap()

        assert wt_path.exists(), "a DB-tracked worktree must never be reaped by the orphan pass"
        assert not any("tracked-feat" in line for line in results)


class TestStaleRemoteTrackingRefNeverReaped(OrphanWorktreeFixture):
    """The reaper must not read a stale tracking ref as proof the work is pushed.

    ``commits_absent_from_all_remotes`` is a local graph query over
    ``refs/remotes/*``. When a branch is deleted upstream by anything other than
    this clone — a forge's auto-delete-on-merge, or a sibling clone — the local
    tracking ref survives and still contains the tip, so the probe reports "on a
    remote" for work that exists on no remote at all. That misread reaped
    branches carrying real unmerged work.
    """

    def _delete_upstream_only(self, branch: str) -> None:
        """Delete ``branch`` in the bare origin, leaving this clone's tracking ref stale.

        Deliberately NOT ``git push --delete`` from the clone: that removes the
        local tracking ref too, which self-heals the bug and would make this test
        pass against the unfixed code.
        """
        _run_git("update-ref", "-d", f"refs/heads/{branch}", cwd=self.origin)

    def test_unmerged_work_is_kept_when_its_tracking_ref_is_stale(self) -> None:
        wt_path = self._add_orphan("review-fixes", files={"important.txt": "unmerged work"})
        _run_git("push", "-q", "-u", "origin", "review-fixes", cwd=wt_path)
        self._delete_upstream_only("review-fixes")

        results = self._reap()

        assert wt_path.exists(), "orphan holding unmerged work was reaped on a STALE tracking ref"
        assert str(wt_path) in self._registered_paths()
        assert any("unpushed work not on any remote" in line for line in results), results

    def test_branch_merged_upstream_is_still_reaped(self) -> None:
        """The fix must not turn every deleted-upstream branch into a keeper."""
        wt_path = self._add_orphan("shipped-feat", files={"shipped.txt": "work that landed"})
        _run_git("push", "-q", "-u", "origin", "shipped-feat", cwd=wt_path)
        # Fast-forward main upstream to the branch tip, then delete the branch: the
        # commits stay reachable from origin/main, so the worktree IS redundant.
        _run_git("push", "-q", "origin", "HEAD:main", cwd=wt_path)
        self._delete_upstream_only("shipped-feat")

        results = self._reap()

        assert not wt_path.exists(), "orphan whose work is on origin/main should still be reaped"
        assert any("Reaped orphan worktree (work already on remote)" in line for line in results), results

    def test_unreachable_remote_fails_closed_and_reaps_nothing(self) -> None:
        """An unrefreshable clone keeps every orphan — unknown remote state never authorises deletion."""
        wt_path = self._add_orphan("offline-feat", files={"o.txt": "work"})
        _run_git("push", "-q", "-u", "origin", "offline-feat", cwd=wt_path)
        _run_git("remote", "set-url", "origin", str(self.workspace / "gone.git"), cwd=self.repo_main)

        results = self._reap()

        assert wt_path.exists(), "a clone whose remote refs could not be refreshed must keep its orphans"
        assert any("could not refresh remote refs" in line for line in results), results


class TestCapturesUnshippedWorkBeforeDisposition(OrphanWorktreeFixture):
    """A kept orphan is now OBSERVED — it used to be indistinguishable from a busy one."""

    def _record(self, wt_path: Path) -> UnshippedWorkRecord | None:
        return UnshippedWorkRecord.objects.filter(checkout_path=str(wt_path)).first()

    def test_staged_only_orphan_is_captured_with_the_index_in_the_patch(self) -> None:
        wt_path = self._add_orphan("staged-feat", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "staged-feat", cwd=wt_path)
        (wt_path / "f.txt").write_text("staged edit")
        _run_git("add", "f.txt", cwd=wt_path)

        self._reap()

        record = self._record(wt_path)
        assert record is not None, "a staged-only orphan left no durable record"
        assert record.dirty_paths == ["f.txt"]
        patch_text = bundle_path(record.artifact_prefix, ".uncommitted.patch").read_text(encoding="utf-8")
        assert "staged edit" in patch_text

    def test_unpushed_orphan_is_captured_before_it_is_kept(self) -> None:
        wt_path = self._add_orphan("unpushed-capture", files={"new.txt": "unique work"})

        results = self._reap()

        assert wt_path.exists(), "the disposition is unchanged — unpushed work is still KEPT"
        assert any("KEPT orphan" in line for line in results)
        record = self._record(wt_path)
        assert record is not None
        assert len(record.unpushed_commits) == 1
        commits = bundle_path(record.artifact_prefix, ".commits.patch").read_text(encoding="utf-8")
        assert "unique work" in commits

    def test_dry_run_previews_without_capturing(self) -> None:
        wt_path = self._add_orphan("dry-capture", files={"new.txt": "unique work"})

        self._reap(dry_run=True)

        assert self._record(wt_path) is None, "a preview must not write capture artifacts"
        assert not self.captures.exists()

    def test_reaped_orphan_holding_nothing_leaves_no_record(self) -> None:
        wt_path = self._add_orphan("synced-capture", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "synced-capture", cwd=wt_path)

        self._reap()

        assert not wt_path.exists()
        assert self._record(wt_path) is None

    def test_a_control_db_the_capture_cannot_write_does_not_abort_the_sweep(self) -> None:
        kept = self._add_orphan("unpushed-resilient", files={"new.txt": "unique work"})
        reapable = self._add_orphan("synced-resilient", files={"f.txt": "hi"})
        _run_git("push", "-q", "-u", "origin", "synced-resilient", cwd=reapable)

        with patch.object(
            UnshippedWorkRecord.objects,
            "update_or_create",
            side_effect=OperationalError("no such table: teatree_unshippedworkrecord"),
        ):
            results = self._reap()

        assert kept.exists(), "the keep disposition must survive an uncapturable checkout"
        assert not reapable.exists(), "one uncapturable checkout must not abort the rest of the sweep"
        assert any("KEPT orphan" in line for line in results), results


def test_orphan_is_dirty_fails_closed_on_an_unreadable_status(tmp_path: Path) -> None:
    """The raw-orphan reaper's dirt probe gates a checkout removal.

    A status that
    cannot be read must count as DIRTY (keep), never as a clean tree.
    """
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    assert orphan_is_dirty(str(plain)) is True


class TestClaimAppearingDuringOrphanReap(OrphanWorktreeFixture):
    def test_a_claim_after_the_tracked_snapshot_never_loses_new_work(self) -> None:
        wt_path = self._add_orphan("late-claim", files={"landed.txt": "landed\n"})
        _run_git("push", "-q", "-u", "origin", "late-claim", cwd=wt_path)
        late_file = wt_path / "late-uncommitted.txt"
        snapshots: list[set[str]] = []
        proofs: list[str] = []
        rows: list[Worktree] = []
        successful: list[int] = []
        refused: list[str] = []
        original_snapshot = ws_orphans.db_tracked_worktree_paths
        original_proof = ws_orphans.removal_refusal

        def tracked_snapshot() -> set[str]:
            tracked = original_snapshot()
            snapshots.append(set(tracked))
            return set(tracked)

        def proof_then_register_and_claim(candidate: Path, **kwargs: object) -> str:
            refusal = original_proof(candidate, **kwargs)
            if candidate.resolve() != wt_path.resolve() or proofs:
                return refusal
            proofs.append(refusal)
            if not refusal:
                ticket = Ticket.objects.create(
                    overlay="test",
                    state=Ticket.State.MERGED,
                    issue_url="https://example.invalid/issues/1",
                )
                row = Worktree.objects.create(
                    overlay="test",
                    ticket=ticket,
                    repo_path="myrepo",
                    branch="late-claim",
                    extra={"worktree_path": str(wt_path), "clone_path": str(self.repo_main)},
                )
                rows.append(row)
                try:
                    acquire(row, holder="late-writer", holder_session="orphan-race", lease_seconds=3600)
                except WorktreeOccupiedError as exc:
                    refused.append(str(exc))
                else:
                    successful.append(row.pk)
                    late_file.write_text("new work belongs to the successful claimant\n", encoding="utf-8")
            return refusal

        with (
            patch.object(ws_orphans, "db_tracked_worktree_paths", side_effect=tracked_snapshot),
            patch.object(ws_orphans, "removal_refusal", side_effect=proof_then_register_and_claim),
            patch("teatree.core.cleanup.removal_proof.find_open_pr_for_branch", return_value=PrProbe.none()),
        ):
            outcomes = self._reap()

        assert len(snapshots) == 1
        assert str(wt_path.resolve()) not in snapshots[0]
        assert proofs == [""], outcomes
        assert len(rows) == 1, outcomes
        row = rows[0]
        row.refresh_from_db()
        holder = occupancy_holder(row)
        if successful:
            assert wt_path.is_dir(), "orphan reap deleted a successfully claimed checkout"
            assert late_file.read_text(encoding="utf-8") == "new work belongs to the successful claimant\n"
            assert holder is not None
            assert holder.holder == "late-writer"
        else:
            assert len(refused) == 1
            assert "busy or unavailable" in refused[0]
            assert holder is None
            assert not late_file.exists()
