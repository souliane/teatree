"""The housekeeping loop's registered global jobs, run against real registry rows and checkouts."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from teatree.core.models import Ticket, Worktree
from teatree.loops.housekeeping.loop import MINI_LOOP
from tests.teatree_core.worktree.test_dead_row_release import _DeadRowCase


class GlobalJobsReleaseDeadRowsTest(_DeadRowCase):
    def _run_global_dead_row_job(self) -> None:
        (job,) = [
            job for job in MINI_LOOP.build_jobs() if job.overlay == "" and job.scanner.name == "dead_worktree_rows"
        ]
        with patch("teatree.loop.scanners.dead_worktree_rows.worktree_root", return_value=self.workspace):
            job.scanner.scan()

    def test_one_run_releases_the_ignored_ticket_row_and_keeps_the_live_and_pinned_rows(self) -> None:
        dead, dead_path = self._dead_row_with_gone_ref("ignored")
        Ticket.objects.filter(pk=dead.ticket_id).update(state=Ticket.State.IGNORED)
        live_path = self._worktree_on("live", commit="feat: in progress")
        live = self._register(live_path, branch="live")
        pinned, pinned_path = self._dead_row_with_gone_ref("pinned")
        pinned.extra = {**pinned.extra, "reaper_pinned": True}
        pinned.save(update_fields=["extra"])

        self._run_global_dead_row_job()

        assert not Worktree.objects.filter(pk=dead.pk).exists()
        assert dead_path.is_dir()
        assert Worktree.objects.filter(pk=live.pk).exists()
        assert Worktree.objects.filter(pk=pinned.pk).exists()
        assert pinned_path.is_dir()


class TheFoldedDutiesFireFromHousekeepingTest(TestCase):
    def _global_job_names(self, mode: str) -> list[str]:
        with (
            patch("teatree.loop.global_scanner_factories._resolve_t3_repo", return_value=Path("/srv/teatree")),
            patch("teatree.core.mode_resolution.resolve_active_mode", return_value=SimpleNamespace(name=mode)),
        ):
            return [job.scanner.name for job in MINI_LOOP.build_jobs() if job.overlay == ""]

    def test_an_ordinary_posture_runs_the_ratchet_read_and_the_owner_dm_sweep_beside_the_rest(self) -> None:
        names = self._global_job_names("present")
        assert {"ratchet_staleness", "dm_sweep", "override_lift"} <= set(names)

    def test_the_token_outage_posture_runs_the_ratchet_read_alone(self) -> None:
        assert self._global_job_names("token-outage") == ["ratchet_staleness"]


class LoopModuleImportTest(SimpleTestCase):
    def test_importing_the_loop_module_leaves_the_orm_to_tick_time(self) -> None:
        src = Path(__file__).resolve().parents[3] / "src"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import teatree.loops.housekeeping.loop; "
                    "assert 'teatree.core.models' not in sys.modules"
                ),
                str(src),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
