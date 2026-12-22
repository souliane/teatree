# test-path: cross-cutting
"""Relocate teatree-managed worktrees to the per-overlay dir (real git).

Integration-first: a real ``git`` clone + worktree under ``tmp_path`` and real
``Worktree`` rows. Asserts ``git worktree move`` updates git's metadata AND the
DB row, that locked / dirty / active worktrees are SKIPPED, that the run is
idempotent and dry-run-safe, and that one failed move never aborts the rest.
"""

import subprocess
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError
from django.test import TestCase

from teatree.core.management.commands._workspace.relocate import RelocateIO, run_relocate
from teatree.core.models import Session, Ticket, Worktree
from teatree.core.models.external_delivery import mark_external_delivery
from teatree.core.models.types import WorktreeExtra, WorktreeSiblingFields
from tests._git_repo import make_git_repo
from tests.teatree_core.cleanup._shared import _GIT, _clean_env, _run_git


def _io() -> RelocateIO:
    return RelocateIO(write_out=lambda _m: None, write_err=lambda _m: None)


class _RelocateCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(Path, "home", return_value=self._tmp()))
        self.old_ws = self._tmp() / "workspace"
        self.new_ws = self._tmp() / "workspace" / "t3-workspaces" / "test"
        self.clone = self.old_ws / "myrepo"
        self.clone.mkdir(parents=True)
        _run_git("init", "-q", "-b", "main", cwd=self.clone)
        _run_git("config", "user.email", "t@t", cwd=self.clone)
        _run_git("config", "user.name", "t", cwd=self.clone)
        _run_git("commit", "--allow-empty", "-q", "-m", "init", cwd=self.clone)
        self.branch = "12-fix-thing"
        self.old_wt = self.old_ws / self.branch / "myrepo"
        _run_git("worktree", "add", "-q", "-b", self.branch, str(self.old_wt), cwd=self.clone)

    def _tmp(self) -> Path:
        # Each TestCase method gets a fresh tmp via the addCleanup-managed dir.
        if not hasattr(self, "_tmpdir"):
            # Relocation resolves paths before consulting the mount table. Match
            # that physical spelling on macOS, where ``/var`` is ``/private/var``.
            self._tmpdir = Path(tempfile.mkdtemp()).resolve()
            self.addCleanup(
                lambda: subprocess.run(["/bin/rm", "-rf", str(self._tmpdir)], check=False, env=_clean_env())
            )
        return self._tmpdir

    def _make_row(self, *, issue: int = 12, wt_path: Path | None = None, clone_path: Path | None = None) -> Worktree:
        ticket = Ticket.objects.create(overlay="test", issue_url=f"https://example.com/issues/{issue}")
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="myrepo",
            branch=self.branch,
            extra={
                "worktree_path": str(wt_path if wt_path is not None else self.old_wt),
                "clone_path": str(clone_path if clone_path is not None else self.clone),
            },
        )

    def _registered(self) -> str:
        return subprocess.run(
            [_GIT, "-C", str(self.clone), "worktree", "list"],
            check=True,
            capture_output=True,
            text=True,
            env=_clean_env(),
        ).stdout


class TestMove(_RelocateCase):
    def test_disallowed_target_root_refuses_before_moving(self) -> None:
        worktree = self._make_row()
        outside = self._tmp() / "elsewhere"

        result = run_relocate("test", outside, _io(), dry_run=False)

        assert not result.moved
        assert any("outside allowed worktree roots" in line for line in result.failed)
        assert not outside.exists()
        assert self.old_wt.exists()
        worktree.refresh_from_db()
        assert worktree.worktree_path == str(self.old_wt)

    def test_moves_worktree_updates_git_metadata_and_db_row(self) -> None:
        wt = self._make_row()
        target = self.new_ws / self.branch / "myrepo"

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert result.moved
        assert not result.failed
        assert target.is_dir()
        assert not self.old_wt.exists()
        # git's worktree admin points at the NEW path (a raw mv would not do this).
        registered = self._registered()
        assert str(target.resolve()) in registered
        assert str(self.old_wt) not in registered
        wt.refresh_from_db()
        assert wt.worktree_path == str(target.resolve())

    def test_alias_spelled_overlay_still_matches(self) -> None:
        # The worktree.overlay "test" matches a t3-prefixed request canonically.
        self._make_row()
        result = run_relocate("t3-test", self.new_ws, _io(), dry_run=False)
        assert result.moved


class TestSkips(_RelocateCase):
    def test_skips_dirty_worktree(self) -> None:
        wt = self._make_row()
        (self.old_wt / "scratch.txt").write_text("uncommitted", encoding="utf-8")

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert not result.moved
        assert any("uncommitted changes" in line for line in result.skipped)
        assert self.old_wt.exists()
        wt.refresh_from_db()
        assert wt.worktree_path == str(self.old_wt)

    def test_skips_locked_worktree(self) -> None:
        self._make_row()
        _run_git("worktree", "lock", str(self.old_wt), cwd=self.clone)

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert not result.moved
        assert any("git-locked" in line for line in result.skipped)
        assert self.old_wt.exists()

    def test_skips_worktree_with_live_session(self) -> None:
        wt = self._make_row()
        Session.objects.create(overlay="test", ticket=wt.ticket)  # ended_at is null → live

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert not result.moved
        assert any("live session" in line for line in result.skipped)
        assert self.old_wt.exists()

    def test_skips_worktree_whose_ticket_is_hand_delivered(self) -> None:
        wt = self._make_row()
        mark_external_delivery(wt.ticket)

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert not result.moved
        assert any("external-delivery lease" in line for line in result.skipped)
        assert self.old_wt.exists()

    def test_skips_when_cwd_inside_worktree(self) -> None:
        self._make_row()
        with patch(
            "teatree.core.management.commands._workspace.relocate.active_cwd",
            return_value=self.old_wt.resolve(),
        ):
            result = run_relocate("test", self.new_ws, _io(), dry_run=False)
        assert not result.moved
        assert any("active worktree" in line for line in result.skipped)


class TestIdempotentAndDryRun(_RelocateCase):
    def test_disallowed_old_clone_root_is_refused_even_when_worktree_is_already_under_it(self) -> None:
        wt = self._make_row()
        result = run_relocate("test", self.old_ws, _io(), dry_run=False)
        assert not result.moved
        assert any("outside allowed worktree roots" in line for line in result.failed)
        assert self.old_wt.exists()
        wt.refresh_from_db()
        assert wt.worktree_path == str(self.old_wt)

    def test_idempotent_when_already_under_an_allowed_target(self) -> None:
        settled = self.new_ws / self.branch / "myrepo"
        settled.parent.mkdir(parents=True)
        _run_git("worktree", "move", str(self.old_wt), str(settled), cwd=self.clone)
        wt = self._make_row(wt_path=settled)

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert not result.moved
        assert not result.failed
        assert any("already under" in line for line in result.skipped)
        wt.refresh_from_db()
        assert wt.worktree_path == str(settled)

    def test_worktree_base_itself_is_an_allowed_target(self) -> None:
        self._make_row()
        base = self._tmp() / "workspace" / "t3-workspaces"

        result = run_relocate("test", base, _io(), dry_run=True)

        assert result.moved
        assert not result.failed

    def test_dry_run_plans_without_moving(self) -> None:
        wt = self._make_row()
        result = run_relocate("test", self.new_ws, _io(), dry_run=True)
        assert result.dry_run
        assert result.moved  # planned line present
        assert self.old_wt.exists()  # nothing moved
        assert not (self.new_ws / self.branch / "myrepo").exists()
        wt.refresh_from_db()
        assert wt.worktree_path == str(self.old_wt)


class TestMountBoundaryRefusal(_RelocateCase):
    """A move across a mount-point boundary is refused BY NAME, never attempted.

    ``git worktree move`` is a ``rename(2)``, which returns ``EXDEV`` between mount
    points even when both sides report the same ``st_dev`` — two bind mounts of one
    filesystem. A bind mount cannot be created without root, so the mount table is
    synthetic while both paths are real: this asserts their ``st_dev`` AGREES, which
    is what makes the refusal keyed on the mount point rather than the device.

    Anti-vacuity: without the boundary check this worktree MOVES (both dirs are on
    one real mount here), so ``not result.moved`` is falsifiable.
    """

    @contextmanager
    def _pinned_table(self, *mount_points: Path) -> Generator[None]:
        rows = [f"36 28 252:0 / {point} rw,relatime - ext4 /dev/mapper/vg-root rw" for point in mount_points]
        mountinfo = self._tmp() / "mountinfo"
        mountinfo.write_text("\n".join(rows) + "\n", encoding="utf-8")
        with patch("teatree.utils.mount_points._MOUNTINFO", mountinfo):
            yield

    def test_a_cross_mount_relocate_is_skipped_naming_the_boundary(self) -> None:
        wt = self._make_row()
        assert Path(self.old_ws).stat().st_dev == Path(self._tmp()).stat().st_dev
        self.new_ws.mkdir(parents=True)

        with self._pinned_table(Path("/"), self.old_ws, self.new_ws):
            result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert not result.moved
        assert not result.failed  # a named refusal, never an unexplained rc=128
        assert any("mount-point boundary" in line and "EXDEV" in line for line in result.skipped)
        assert any(str(self.old_ws) in line and str(self.new_ws) in line for line in result.skipped)
        assert self.old_wt.exists()
        wt.refresh_from_db()
        assert wt.worktree_path == str(self.old_wt)

    def test_the_boundary_is_reported_ahead_of_a_transient_reason(self) -> None:
        # Dirty AND across a boundary: reporting "uncommitted changes" invites a
        # commit-and-retry that cannot succeed, so the structural reason wins.
        self._make_row()
        (self.old_wt / "scratch.txt").write_text("uncommitted", encoding="utf-8")
        self.new_ws.mkdir(parents=True)

        with self._pinned_table(Path("/"), self.old_ws, self.new_ws):
            result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert any("mount-point boundary" in line for line in result.skipped)
        assert not any("uncommitted changes" in line for line in result.skipped)

    def test_one_shared_mount_point_still_moves(self) -> None:
        # The control: same table, one mount covering both — the refusal is keyed on
        # the boundary, not on the mere presence of a mount table.
        self._make_row()

        with self._pinned_table(Path("/")):
            result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert result.moved
        assert not result.skipped

    def test_an_unreadable_mount_table_still_attempts_the_move(self) -> None:
        # Unknown is not a refusal: the move goes ahead and git's own stderr speaks.
        self._make_row()

        with patch("teatree.utils.mount_points._MOUNTINFO", self._tmp() / "absent"):
            result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert result.moved


class TestContinuesPastFailure(_RelocateCase):
    def test_a_failed_move_reports_gits_own_stderr(self) -> None:
        # The `fatal:` line is what makes the failure diagnosable at all — never swallowed.
        bad_clone = make_git_repo(self._tmp() / "another-repo")
        self._make_row(clone_path=bad_clone)

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert any("fatal:" in line for line in result.failed)

    def test_one_failed_move_does_not_abort_the_run(self) -> None:
        # A second repo+worktree that WILL move; the first names a clone it is no worktree of, so
        # `git worktree move` fails — the run must report it and still move the second.
        good = self._make_row()
        bad_clone = make_git_repo(self._tmp() / "another-repo")
        bad = self._make_row(issue=98, clone_path=bad_clone)
        # Give the bad row its own on-disk worktree so it reaches the move step.
        bad_wt = self.old_ws / "98-other" / "myrepo"
        _run_git("worktree", "add", "-q", "-b", "98-other", str(bad_wt), cwd=self.clone)
        bad.extra = {**bad.extra, "worktree_path": str(bad_wt)}
        bad.save(update_fields=["extra"])

        result = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert len(result.moved) == 1
        assert len(result.failed) == 1
        good.refresh_from_db()
        assert good.worktree_path == str((self.new_ws / self.branch / "myrepo").resolve())
        bad.refresh_from_db()
        assert bad.worktree_path == str(bad_wt)  # unchanged after the failed move


class TestCliWiring(_RelocateCase):
    def test_relocate_command_resolves_overlay_and_target_and_moves(self) -> None:
        # The subcommand resolves the active overlay (T3_OVERLAY_NAME) and its per-overlay target root.
        wt = self._make_row()
        target = self.new_ws / self.branch / "myrepo"
        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "test"}):
            out = cast("list[str]", call_command("workspace", "relocate"))
        assert any("moved" in line for line in out)
        assert target.is_dir()
        wt.refresh_from_db()
        assert wt.worktree_path == str(target.resolve())

    def test_relocate_command_dry_run_touches_nothing(self) -> None:
        self._make_row()
        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "test"}):
            out = cast("list[str]", call_command("workspace", "relocate", dry_run=True))
        assert any("would move" in line for line in out)
        assert self.old_wt.exists()


class TestHalfMoveReconcile(_RelocateCase):
    """A git move that succeeds but whose DB-row save throws is self-healed (#regroup).

    The reviewer's gap: ``_move_one`` did ``git.worktree_move`` then ``save`` — if
    save threw AFTER the git move, disk/git pointed at ``target`` but the row still
    said ``old``, and the next run skipped it forever as a stale row. The fix reports
    the half-move instead of aborting, and a subsequent run reconciles the row.
    """

    def test_git_move_succeeds_but_row_save_fails_then_reconciles(self) -> None:
        wt = self._make_row()
        target = self.new_ws / self.branch / "myrepo"

        # Make the post-move ``worktree_path`` write throw, leaving git +
        # disk at ``target`` while the row still records the OLD (now-gone) path.
        real_merge_extra = Worktree.merge_extra

        def fail_path_write(
            self_wt: Worktree, *, set_keys: WorktreeExtra | None = None, also_set: WorktreeSiblingFields | None = None
        ) -> None:
            if set_keys and "worktree_path" in set_keys:
                msg = "simulated DB failure mid-relocate"
                raise OperationalError(msg)
            real_merge_extra(self_wt, set_keys=set_keys, also_set=also_set)

        with patch.object(Worktree, "merge_extra", fail_path_write):
            first = run_relocate("test", self.new_ws, _io(), dry_run=False)

        assert target.is_dir()  # the git move happened
        assert not self.old_wt.exists()
        assert first.failed  # reported, never silently lost
        assert not first.moved
        wt.refresh_from_db()
        assert wt.worktree_path == str(self.old_wt)  # row NOT updated — stale

        # A subsequent run RECONCILES the stale row to the already-moved location
        # (anti-vacuity: without the reconcile step it is skipped forever).
        out_lines: list[str] = []
        capturing_io = RelocateIO(write_out=out_lines.append, write_err=lambda _m: None)
        second = run_relocate("test", self.new_ws, capturing_io, dry_run=False)
        assert second.moved  # healed (a positive outcome), not skipped as a stale row
        assert not second.skipped
        assert any("reconcil" in line.lower() for line in out_lines)
        wt.refresh_from_db()
        assert Path(wt.worktree_path) == target.resolve()

    def test_dry_run_reports_half_move_without_writing(self) -> None:
        # Manufacture the half-move state directly (git move done, row left stale),
        # then a --dry-run run plans the reconcile but writes nothing.
        wt = self._make_row()
        target = self.new_ws / self.branch / "myrepo"
        target.parent.mkdir(parents=True, exist_ok=True)
        _run_git("worktree", "move", str(self.old_wt), str(target), cwd=self.clone)
        # The row still records the OLD path (the half-move).
        assert wt.worktree_path == str(self.old_wt)

        result = run_relocate("test", self.new_ws, _io(), dry_run=True)

        assert result.moved  # the reconcile is PLAN_RECORDED (not skipped as a stale row)
        assert not result.skipped
        wt.refresh_from_db()
        assert wt.worktree_path == str(self.old_wt)  # nothing written under dry-run
