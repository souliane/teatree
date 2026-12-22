"""The disk ladder's done-worktree step runs in bounded slices that resume, through ``free_resources``."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.cleanup import removal_gate
from teatree.core.cleanup.deletion_ledger import read_ledger
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.models import Ticket, Worktree
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.core.worktree.worktree_done import ReapOutcome
from teatree.loop import done_worktree_slice, mechanical_resources
from teatree.loop.done_worktree_slice import MAX_ROWS_PER_SLICE
from teatree.loop.mechanical_resources import free_resources
from tests.teatree_core.cleanup._shared import _run_git
from tests.teatree_core.test_worktree_done import _ReaperFixture

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_WORKTREE_STEP = mechanical_resources._DONE_WORKTREES_STEP
_PAYLOAD = {"resource": "disk"}


def _start_at_worktree_step() -> None:
    marker = ResourcePressureMarker.load()
    marker.disk_reclaim_cursor = _WORKTREE_STEP
    marker.save(update_fields=["disk_reclaim_cursor"])


def _rows(count: int, *, state: str = Ticket.State.MERGED) -> list[Worktree]:
    rows = []
    for index in range(count):
        ticket = Ticket.objects.create(issue_url=f"https://example.com/{state}/issues/{index}", state=state)
        rows.append(
            Worktree.objects.create(overlay="test", ticket=ticket, repo_path="org/repo", branch=f"b-{state}-{index}")
        )
    return rows


class _KilledAtTheDeadline(BaseException):
    """What the tick deadline does to a pass: nothing after it runs, no handler sees it."""


class _RecordingReaper:
    """Stands in for the per-row reap; advances a fake clock by ``seconds_per_row`` on each row."""

    def __init__(self, clock: list[float], *, seconds_per_row: float = 0.0, die_on: int | None = None) -> None:
        self.clock = clock
        self.seconds_per_row = seconds_per_row
        self.die_on = die_on
        self.seen: list[int] = []

    def __call__(self, worktree: Worktree, *, workspace: Path, dry_run: bool) -> ReapOutcome:
        assert dry_run is False
        if worktree.pk == self.die_on:
            raise _KilledAtTheDeadline
        self.seen.append(worktree.pk)
        self.clock[0] += self.seconds_per_row
        return ReapOutcome("kept", f"KEPT wt#{worktree.pk}")


class _DeletingReaper:
    """Deletes each row as the real reaper's ``cleanup_worktree`` does, which leaves ``worktree.pk`` as ``None``."""

    def __init__(self) -> None:
        self.reaped: list[int] = []

    def __call__(self, worktree: Worktree, *, workspace: Path, dry_run: bool) -> ReapOutcome:
        assert dry_run is False
        self.reaped.append(worktree.pk)
        worktree.delete()
        return ReapOutcome("wiped", f"Cleaned: {worktree.repo_path} ({worktree.branch})")


class ResumableDoneWorktreeStepTests(TestCase):
    def setUp(self) -> None:
        self.clock = [0.0]
        for patcher in (
            patch.object(mechanical_resources.time, "monotonic", side_effect=lambda: self.clock[0]),
            patch.object(done_worktree_slice.time, "monotonic", side_effect=lambda: self.clock[0]),
            patch.object(mechanical_resources, "_run_uv_cache_prune"),
            patch.object(mechanical_resources, "_clean_stale_statusline"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        _start_at_worktree_step()

    def _run(self, reaper: _RecordingReaper, *, payload: dict | None = None) -> ResourcePressureMarker:
        with patch.object(done_worktree_slice, "reap_or_report", side_effect=reaper):
            free_resources(dict(payload or _PAYLOAD))
        return ResourcePressureMarker.load()

    def test_a_slice_that_runs_out_of_time_resumes_at_the_next_row(self) -> None:
        rows = _rows(5)
        first = _RecordingReaper(self.clock, seconds_per_row=25.0)

        marker = self._run(first)

        assert first.seen == [rows[0].pk, rows[1].pk, rows[2].pk]
        assert marker.disk_reclaim_cursor == _WORKTREE_STEP
        assert marker.disk_reclaim_worktree_cursor == rows[2].pk
        assert marker.last_freed_at is None
        assert "DEFER done worktrees" in marker.last_plan

        self.clock[0] = 0.0
        second = _RecordingReaper(self.clock)
        marker = self._run(second)

        assert second.seen == [rows[3].pk, rows[4].pk]
        assert marker.disk_reclaim_worktree_cursor == 0
        assert marker.disk_reclaim_cursor == 0
        assert marker.last_freed_at is not None

    def test_a_slice_handles_at_most_the_row_cap(self) -> None:
        rows = _rows(MAX_ROWS_PER_SLICE + 2)
        reaper = _RecordingReaper(self.clock)

        marker = self._run(reaper)

        assert reaper.seen == [row.pk for row in rows[:MAX_ROWS_PER_SLICE]]
        assert marker.disk_reclaim_worktree_cursor == rows[MAX_ROWS_PER_SLICE - 1].pk

    def test_rows_of_live_tickets_are_never_handed_to_the_reaper(self) -> None:
        live = _rows(2, state=Ticket.State.WORK_STARTED) + _rows(1, state=Ticket.State.PR_OPENED)
        done = _rows(1, state=Ticket.State.DELIVERED)
        reaper = _RecordingReaper(self.clock)

        self._run(reaper)

        assert reaper.seen == [done[0].pk]
        assert not set(reaper.seen) & {row.pk for row in live}

    def test_an_occupied_row_of_a_merged_ticket_is_never_handed_to_the_reaper(self) -> None:
        occupied, free = _rows(2)
        Worktree.objects.filter(pk=occupied.pk).update(occupied_by="slot-3")
        reaper = _RecordingReaper(self.clock)

        self._run(reaper)

        assert reaper.seen == [free.pk]

    def test_a_row_the_pass_died_on_is_skipped_once_by_the_next_pass(self) -> None:
        rows = _rows(3)
        dying = _RecordingReaper(self.clock, die_on=rows[1].pk)
        with pytest.raises(_KilledAtTheDeadline):
            self._run(dying)
        assert ResourcePressureMarker.load().disk_reclaim_worktree_inflight == rows[1].pk

        after = _RecordingReaper(self.clock)
        marker = self._run(after)

        assert dying.seen == [rows[0].pk]
        assert after.seen == [rows[2].pk]
        assert f"SKIPPED wt#{rows[1].pk}" in marker.last_plan
        assert marker.disk_reclaim_worktree_inflight is None

    def test_the_earlier_steps_run_again_once_the_sweep_has_finished(self) -> None:
        _rows(1)
        self._run(_RecordingReaper(self.clock))
        uv_prune = mechanical_resources._run_uv_cache_prune
        uv_prune.reset_mock()

        marker = ResourcePressureMarker.load()
        marker.last_freed_at = None
        marker.save(update_fields=["last_freed_at"])
        self._run(_RecordingReaper(self.clock))

        uv_prune.assert_called_once()

    def test_a_slice_that_deletes_every_row_reaps_them_all_and_finishes(self) -> None:
        rows = _rows(2)
        reaper = _DeletingReaper()

        with patch.object(done_worktree_slice, "reap_or_report", side_effect=reaper):
            free_resources(dict(_PAYLOAD))
        marker = ResourcePressureMarker.load()

        assert reaper.reaped == [row.pk for row in rows]
        assert not Worktree.objects.filter(pk__in=reaper.reaped).exists()
        assert marker.disk_reclaim_worktree_inflight is None
        assert marker.disk_reclaim_worktree_cursor == 0
        assert marker.disk_reclaim_cursor == 0
        assert marker.last_freed_at is not None


class DoneWorktreeStepKeepsWorkTests(_ReaperFixture):
    """Real git under tmp_path: the ladder's slice removes only what the reaper proves redundant."""

    @pytest.fixture(autouse=True)
    def _ladder_on_this_workspace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mechanical_resources, "worktree_root", lambda: str(self.workspace))
        monkeypatch.setattr(mechanical_resources, "_run_uv_cache_prune", lambda: None)
        monkeypatch.setattr("teatree.core.cleanup.cleanup.drop_db", lambda *_args, **_kwargs: None)
        # The forge answers "no open merge request, no merge at this tip": git alone decides.
        monkeypatch.setattr(
            "teatree.core.work_disposition.facts.find_open_pr_for_branch", lambda *_a, **_k: PrProbe.none()
        )
        monkeypatch.setattr("teatree.core.work_disposition.facts.forge_merged_tip_captured", lambda *_a, **_k: False)
        _start_at_worktree_step()

    def _land_on_main(self) -> None:
        self._push_branch()
        _run_git("merge", "-q", "--no-ff", "-m", "merge the feature", self.slug, cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)

    def test_a_merged_ticket_whose_work_is_on_the_default_branch_is_removed_and_recorded(self) -> None:
        self._land_on_main()
        self._make_worktree(Ticket.State.MERGED)

        free_resources(dict(_PAYLOAD))

        assert not self.wt_path.exists()
        (record,) = read_ledger()
        assert record.path == str(self.wt_path)
        assert record.size_bytes > 0
        assert record.verdict == "LANDED"
        assert record.evidence
        assert record.source == done_worktree_slice.LEDGER_SOURCE

    def test_a_retro_recorded_ticket_whose_work_is_on_the_default_branch_is_removed(self) -> None:
        self._land_on_main()
        self._make_worktree(Ticket.State.RETRO_RECORDED)

        free_resources(dict(_PAYLOAD))

        assert not self.wt_path.exists()
        assert [record.path for record in read_ledger()] == [str(self.wt_path)]

    def test_an_unpushed_commit_of_a_retro_recorded_ticket_is_never_removed(self) -> None:
        worktree = self._make_worktree(Ticket.State.RETRO_RECORDED)

        free_resources(dict(_PAYLOAD))

        assert self.wt_path.is_dir()
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_pushed_work_that_is_not_on_the_default_branch_is_kept_with_its_verdict(self) -> None:
        self._push_branch()
        worktree = self._make_worktree(Ticket.State.MERGED)

        free_resources(dict(_PAYLOAD))

        assert self.wt_path.is_dir()
        assert Worktree.objects.filter(pk=worktree.pk).exists()
        assert f"KEPT wt#{worktree.pk} 'feat-x': PUSHED-NO-MR" in ResourcePressureMarker.load().last_plan
        assert read_ledger() == []

    def test_a_disposition_call_that_fails_keeps_the_checkout(self) -> None:
        self._land_on_main()
        self._make_worktree(Ticket.State.MERGED)

        with patch.object(removal_gate, "assess_checkout", side_effect=RuntimeError("the forge did not answer")):
            free_resources(dict(_PAYLOAD))

        assert self.wt_path.is_dir()
        assert "ERROR: the disposition call failed" in ResourcePressureMarker.load().last_plan

    def test_a_ledger_that_cannot_be_written_keeps_the_checkout(self) -> None:
        self._land_on_main()
        self._make_worktree(Ticket.State.MERGED)

        with patch.object(done_worktree_slice, "ledger_writable", return_value=False):
            free_resources(dict(_PAYLOAD))

        assert self.wt_path.is_dir()
        assert "the deletion ledger is not writable" in ResourcePressureMarker.load().last_plan

    def test_an_unpushed_commit_is_never_removed(self) -> None:
        worktree = self._make_worktree(Ticket.State.MERGED)

        free_resources(dict(_PAYLOAD))

        assert self.wt_path.is_dir()
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_an_uncommitted_edit_is_never_removed(self) -> None:
        self._push_branch()
        (self.wt_path / "feat.txt").write_text("an edit nobody committed\n", encoding="utf-8")
        self._make_worktree(Ticket.State.MERGED)

        free_resources(dict(_PAYLOAD))

        assert (self.wt_path / "feat.txt").read_text(encoding="utf-8") == "an edit nobody committed\n"

    def test_a_live_ticket_checkout_is_never_removed(self) -> None:
        self._push_branch()
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)
        self._make_worktree(Ticket.State.WORK_STARTED)

        free_resources(dict(_PAYLOAD))

        assert self.wt_path.is_dir()


class OneReclaimAtATimeTests(TestCase):
    """The loop tick and the deploy verb share one lease, so two ladders never run at once."""

    def test_a_second_reclaim_runs_no_step_while_the_first_holds_the_lease(self) -> None:
        from teatree.core.models import LoopLease

        assert LoopLease.objects.acquire(mechanical_resources.DISK_RECLAIM_LEASE, owner="the-other-caller")
        with patch.object(mechanical_resources, "_execute_disk") as execute:
            free_resources(dict(_PAYLOAD))

        execute.assert_not_called()
        assert "another disk reclaim is running" in ResourcePressureMarker.load().last_plan

    def test_the_lease_is_free_again_after_a_pass(self) -> None:
        with patch.object(mechanical_resources, "_execute_disk", return_value=False) as execute:
            free_resources(dict(_PAYLOAD))
            free_resources(dict(_PAYLOAD))

        assert execute.call_count == 2
