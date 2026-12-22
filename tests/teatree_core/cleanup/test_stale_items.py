"""A stale item the automatic cleanup could remove and left after its pass turns the health check red, by kind."""

import io
import os
import subprocess
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase, override_settings

from teatree import paths
from teatree.cli.doctor.checks_worktree_health import check_worktree_health
from teatree.core.cleanup.artifact_eviction import ArtifactEvictionPlan
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.models import Ticket, Worktree
from teatree.core.retention.scratch import ScratchSweepPlan
from teatree.core.tasks import TeardownDispatch
from teatree.task_queues import tasks_setting
from tests.teatree_core.cleanup._shared import _GIT, _clean_env

_SWEEP = "teatree.loop.mechanical_artifacts"
_LEFT = "the automatic cleanup could remove are still there after its pass"
_RESUME_REF = "refs/t3-resume/an-old-session"
_KINDS = ("finished-ticket records", "unregistered checkouts", "merged branches", "resume references")
_LONG_AGO = time.time() - 30 * 86400


def _git(*args: str, cwd: Path) -> str:
    dated = {**_clean_env(), "GIT_AUTHOR_DATE": f"@{int(_LONG_AGO)}", "GIT_COMMITTER_DATE": f"@{int(_LONG_AGO)}"}
    return subprocess.run([_GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=dated).stdout


@override_settings(TASKS=tasks_setting())
class StaleItemsLeftAfterAPassTests(TestCase):
    @pytest.fixture(autouse=True)
    def _clone(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "workspace"
        self.clone = self.workspace / "repo"
        origin = tmp_path / "origin.git"
        origin.mkdir()
        _git("init", "-q", "--bare", "-b", "main", cwd=origin)
        self.clone.mkdir(parents=True)
        _git("init", "-q", "-b", "main", cwd=self.clone)
        _git("config", "user.email", "t@t", cwd=self.clone)
        _git("config", "user.name", "t", cwd=self.clone)
        _git("remote", "add", "origin", str(origin), cwd=self.clone)
        (self.clone / "README").write_text("x")
        _git("add", "-A", cwd=self.clone)
        _git("commit", "-q", "-m", "initial", cwd=self.clone)
        _git("push", "-q", "-u", "origin", "main", cwd=self.clone)
        self.captures = tmp_path / "captures"
        self.env_root = tmp_path / "env-root"
        self.env_root.mkdir()

    def setUp(self) -> None:
        from teatree.loop import mechanical_artifacts

        empty = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        for patcher in (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch.object(paths, "auto_isolated_worktrees_dir", return_value=self.env_root),
            patch("teatree.core.cleanup.checkout_registry.checkout_scan_roots", return_value=(self.workspace,)),
            patch("teatree.core.worktree.clone_paths.standing_directory", return_value=self.clone),
            patch("teatree.core.cleanup.unshipped_work.get_data_dir", return_value=self.captures),
            patch(f"{_SWEEP}.clone_root", return_value=self.workspace),
            patch(f"{_SWEEP}.read_process_table", return_value=ProcessTable(frozenset(), "/host-proc")),
            patch(f"{_SWEEP}.sweep_scratch", return_value=empty),
            patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=empty),
            patch.object(
                mechanical_artifacts, "plan_artifact_eviction", return_value=ArtifactEvictionPlan(refusal="control")
            ),
        ):
            self.enterContext(patcher)

    def _plant_one_of_each_kind(self, *, finished_tickets: int) -> Path:
        for index in range(finished_tickets):
            ticket = Ticket.objects.create(overlay="test")
            ticket.state = Ticket.State.MERGED
            ticket.save(update_fields=["state"])
            Worktree.objects.create(ticket=ticket, overlay="test", repo_path="org/gone", branch=f"done-{index}")
        checkout = self.workspace / "done-checkout" / "repo"
        _git("worktree", "add", "-q", "-b", "done-checkout", str(checkout), cwd=self.clone)
        os.utime(checkout, (_LONG_AGO, _LONG_AGO))
        _git("branch", "merged-feature", "main", cwd=self.clone)
        _git("update-ref", _RESUME_REF, "main", cwd=self.clone)
        return checkout

    def _block_every_removal(self, checkout: Path) -> list[Path]:
        _git("worktree", "lock", str(checkout), cwd=self.clone)
        locks = [
            self.clone / ".git" / "refs" / "heads" / "merged-feature.lock",
            self.clone / ".git" / f"{_RESUME_REF}.lock",
        ]
        for lock in locks:
            lock.write_text("")
        return locks

    def _pass_then_check(self) -> tuple[bool, str]:
        from teatree.loop.mechanical_artifacts import sweep_artifacts

        sweep_artifacts({})
        out = io.StringIO()
        with redirect_stdout(out):
            healthy = check_worktree_health()
        return healthy, out.getvalue()

    def _refs(self) -> str:
        return _git("for-each-ref", "--format=%(refname)", cwd=self.clone)

    def test_each_kind_the_pass_left_turns_the_check_red_and_the_next_full_pass_clears_it(self) -> None:
        checkout = self._plant_one_of_each_kind(finished_tickets=TeardownDispatch.DRAIN_BATCH_LIMIT + 1)
        locks = self._block_every_removal(checkout)

        healthy, said = self._pass_then_check()

        assert not healthy, said
        assert [kind for kind in _KINDS if f"FAIL  1 {kind} {_LEFT}" in said] == list(_KINDS), said
        assert f"ticket {Ticket.objects.order_by('pk').last().pk}" in said

        _git("worktree", "unlock", str(checkout), cwd=self.clone)
        for lock in locks:
            lock.unlink()
        os.utime(checkout, (_LONG_AGO, _LONG_AGO))
        _, said = self._pass_then_check()

        assert _LEFT not in said, said
        assert not checkout.exists()
        assert "refs/heads/merged-feature" not in self._refs()
        assert _RESUME_REF not in self._refs()
        assert "refs/heads/main" in self._refs()

    def test_what_holds_work_no_remote_has_is_kept_and_never_reported(self) -> None:
        dirty = self._plant_one_of_each_kind(finished_tickets=1)
        (dirty / "unsaved.txt").write_text("work in progress")
        _git("checkout", "-q", "-b", "unpushed", cwd=self.clone)
        (self.clone / "new.txt").write_text("only here")
        _git("add", "-A", cwd=self.clone)
        _git("commit", "-q", "-m", "only here", cwd=self.clone)
        _git("update-ref", "refs/t3-resume/unpushed-session", "unpushed", cwd=self.clone)
        _git("checkout", "-q", "main", cwd=self.clone)

        _, said = self._pass_then_check()

        assert _LEFT not in said, said
        assert dirty.exists()
        assert "refs/heads/unpushed" in self._refs()
        assert "refs/t3-resume/unpushed-session" in self._refs()
        assert "refs/heads/merged-feature" not in self._refs()
        assert _RESUME_REF not in self._refs()
