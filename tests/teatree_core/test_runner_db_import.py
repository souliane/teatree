"""Tests for ``WorktreeProvisionRunner`` DB-import gating.

Regression guard for #484: when a worktree has no associated database (the
common case for frontend-only repos), the runner used to call
``overlay.db_import()`` anyway and log a misleading
``WARNING ... DB import failed for <repo> — continuing``. The runner now
skips ``_run_db_import`` entirely when ``worktree.db_name`` is empty.

Also guards the fail-loud contract: when a DB import is needed and fails,
the runner aborts the provision (``ok=False``) before any provision or
post-db step runs — pytest must never get a worktree with no test DB.
"""

import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import Ticket, Worktree
from teatree.core.overlay import DbImportStrategy, OverlayBase, ProvisionStep
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.runners import WorktreeProvisionRunner
from teatree.utils import run_database
from teatree.utils.env import environ
from tests._control_plane import CONTROL_PLANE
from tests._overlay_hooks import bind_hooks


class _RecordingOverlayProvisioning(ProvisioningHooks):
    def __init__(self, overlay: "_RecordingOverlay") -> None:
        self._overlay = overlay

    def post_db_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        self._overlay.post_db_steps_calls += 1
        return []

    def db_import_strategy(self, worktree: Worktree) -> DbImportStrategy | None:
        return {
            "kind": "fallback-chain",
            "source_database": "dev",
            "shared_postgres": True,
            "snapshot_tool": "dslr",
            "restore_order": [],
            "notes": [],
            "worktree_repo_path": worktree.repo_path,
        }

    def db_import(self, worktree: Worktree, **kwargs: Any) -> bool:
        self._overlay.db_import_calls += 1
        return self._overlay._db_import_result


class _RecordingOverlay(OverlayBase):
    """Overlay that records db_import calls and always returns a strategy."""

    def __init__(self, *, db_import_result: bool = True) -> None:
        super().__init__()
        self.db_import_calls: int = 0
        self.provision_steps_calls: int = 0
        self.post_db_steps_calls: int = 0
        self._db_import_result = db_import_result
        bind_hooks(self, _RecordingOverlayProvisioning(self))

    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        self.provision_steps_calls += 1
        return []


class TestRunnerSkipsDbImportWhenNoDbName(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path) -> None:
        self.wt_path = tmp_path / "worktree"
        self.wt_path.mkdir()

    def _make_worktree(self, *, db_name: str) -> Worktree:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/i/484")
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="frontend",
            branch="feature",
            db_name=db_name,
            extra={"worktree_path": str(self.wt_path)},
        )

    def test_import_completion_preserves_extra_written_during_import(self) -> None:
        worktree = self._make_worktree(db_name="")
        worktree.merge_extra(set_keys={"db_import_failures": 1})
        stale = Worktree.objects.get(pk=worktree.pk)
        overlay = _RecordingOverlay()

        def import_with_interleaved_extra(*_args: object, **_kwargs: object) -> bool:
            Worktree.objects.get(pk=worktree.pk).merge_extra(set_keys={"services": {"web": "ready"}})
            return True

        with (
            patch("teatree.utils.db.db_exists", return_value=False),
            patch(
                "teatree.core.runners.worktree_provision.run_timeboxed_db_import",
                side_effect=import_with_interleaved_extra,
            ),
        ):
            assert WorktreeProvisionRunner(stale, overlay=overlay)._run_db_import() is True

        worktree.refresh_from_db()
        assert worktree.extra["services"] == {"web": "ready"}
        assert "db_import_failures" not in worktree.extra

    def test_skips_db_import_when_db_name_empty(self) -> None:
        """Frontend-style worktree (no DB) must not trigger overlay.db_import()."""
        worktree = self._make_worktree(db_name="")
        Worktree.objects.filter(pk=worktree.pk).update(db_name="")  # save() names a new row; blank the stored name
        worktree.refresh_from_db()
        overlay = _RecordingOverlay()

        with patch(
            "teatree.core.runners.worktree_provision._setup_worktree_dir",
            return_value=None,
        ):
            WorktreeProvisionRunner(worktree, overlay=overlay).run()

        assert overlay.db_import_calls == 0

    def test_runs_db_import_when_db_name_set(self) -> None:
        """Backend-style worktree (with DB) still drives overlay.db_import()."""
        worktree = self._make_worktree(db_name="wt_484")
        overlay = _RecordingOverlay()

        with (
            patch(
                "teatree.core.runners.worktree_provision._setup_worktree_dir",
                return_value=None,
            ),
            patch("teatree.utils.db.db_exists", return_value=False),
        ):
            WorktreeProvisionRunner(worktree, overlay=overlay).run()

        assert overlay.db_import_calls == 1

    def test_failed_db_import_aborts_before_provision_steps(self) -> None:
        """A failed DB import is a provision failure — abort before any post-db work.

        Mirrors the fail-loud posture of the standalone ``t3 db import``
        command: migrate/clone must not run against a worktree with no test DB.
        """
        worktree = self._make_worktree(db_name="wt_484")
        overlay = _RecordingOverlay(db_import_result=False)

        with (
            patch(
                "teatree.core.runners.worktree_provision._setup_worktree_dir",
                return_value=None,
            ),
            patch("teatree.utils.db.db_exists", return_value=False),
        ):
            result = WorktreeProvisionRunner(worktree, overlay=overlay).run()

        assert result.ok is False
        assert overlay.db_import_calls == 1
        assert overlay.provision_steps_calls == 0
        assert overlay.post_db_steps_calls == 0


class TestRunPodsHoldTheDatabase(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path) -> None:
        self.wt_path = tmp_path / "worktree"
        self.wt_path.mkdir()

    def test_provisioning_leaves_the_import_and_its_steps_to_the_run_pods_and_reports_it_skipped(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/i/485")
        worktree = Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="backend",
            branch="feature",
            db_name="wt_485",
            extra={"worktree_path": str(self.wt_path)},
        )
        overlay = _RecordingOverlay()
        held = {**CONTROL_PLANE, run_database.SETTING: "17"}

        with (
            patch.dict(os.environ, held),
            patch("teatree.core.runners.worktree_provision._setup_worktree_dir", return_value=None),
            patch("teatree.utils.db.db_exists") as probe,
        ):
            result = WorktreeProvisionRunner(worktree, overlay=overlay).run()

        worktree.refresh_from_db()
        assert result.ok is True
        assert (overlay.db_import_calls, overlay.post_db_steps_calls) == (0, 0)
        probe.assert_not_called()
        assert worktree.extra["provision_report"]["steps"][0] | {"duration": 0} == {
            "name": "db_import",
            "success": True,
            "duration": 0,
            "error": "",
            "required": True,
            "skipped": True,
        }


_ENV_PROBE = "T3_WT_ENV_BLEED_PROBE"


class _EnvCapturingProvisioning(_RecordingOverlayProvisioning):
    """Records the ``os.environ`` state visible inside ``db_import``."""

    def __init__(self, overlay: "_RecordingOverlay", captured: dict[str, str | None]) -> None:
        super().__init__(overlay)
        self._captured = captured

    def env_extra(self, worktree: Worktree) -> dict[str, str]:
        return {_ENV_PROBE: "applied"}

    def db_import(self, worktree: Worktree, **kwargs: Any) -> bool:
        self._overlay.db_import_calls += 1
        self._captured["probe"] = environ().get(_ENV_PROBE)
        self._captured["virtual_env"] = environ().get("VIRTUAL_ENV")
        return self._overlay._db_import_result


class _EnvCapturingOverlay(_RecordingOverlay):
    def __init__(self) -> None:
        super().__init__()
        self.env_inside: dict[str, str | None] = {}
        bind_hooks(self, _EnvCapturingProvisioning(self, self.env_inside))


class TestRunnerScopesOverlayEnvToDbImport(TestCase):
    """The overlay env applied for the DB import must not bleed into the loop process.

    ``_run_db_import`` used to ``os.environ.update(env_extra)`` and never restore
    it (and its ``VIRTUAL_ENV`` drop was a no-op), so one worktree's overlay env
    leaked into every subsequent provision of the long-lived loop process. The
    env is now scoped to the import and restored afterward.
    """

    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path) -> None:
        self.wt_path = tmp_path / "worktree"
        self.wt_path.mkdir()

    def _make_worktree(self) -> Worktree:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/i/envbleed")
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="backend",
            branch="feature",
            db_name="wt_envbleed",
            extra={"worktree_path": str(self.wt_path)},
        )

    def test_overlay_env_visible_during_import_and_restored_after(self) -> None:
        worktree = self._make_worktree()
        overlay = _EnvCapturingOverlay()

        with (
            patch("teatree.core.runners.worktree_provision._setup_worktree_dir", return_value=None),
            patch("teatree.utils.db.db_exists", return_value=False),
            patch.dict(os.environ, {"VIRTUAL_ENV": "/loop/venv"}, clear=False),
        ):
            os.environ.pop(_ENV_PROBE, None)
            result = WorktreeProvisionRunner(worktree, overlay=overlay).run()

            # The env WAS applied for the import (behaviour preserved) with the
            # loop's venv dropped so host pg tools ignore it …
            assert overlay.env_inside["probe"] == "applied"
            assert overlay.env_inside["virtual_env"] is None
            # … and fully restored afterward: no bleed into the process.
            assert _ENV_PROBE not in os.environ
            assert os.environ.get("VIRTUAL_ENV") == "/loop/venv"

        assert result.ok is True, result.detail


class _BlockingDbImportOverlayProvisioning(_RecordingOverlayProvisioning):
    def db_import(self, worktree: Worktree, **kwargs: Any) -> bool:
        self._overlay.db_import_calls += 1
        self._overlay.release.wait(timeout=3)
        return True


class _BlockingDbImportOverlay(_RecordingOverlay):
    """Overlay whose ``db_import`` blocks (a child stuck on its PIPE) until released."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()
        bind_hooks(self, _BlockingDbImportOverlayProvisioning(self))


class TestRunnerDbImportNeverHangs(TestCase):
    """A blocked DB-import aborts the provision loud, never hangs.

    A DB-import stuck on a missing DSLR snapshot (no output, blocked on a child
    PIPE) must abort the provision loud and non-zero instead of hanging silently
    for 10+ minutes.
    """

    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path) -> None:
        self.wt_path = tmp_path / "worktree"
        self.wt_path.mkdir()

    def test_blocking_db_import_aborts_loud(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/i/2244")
        worktree = Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="backend",
            branch="feature",
            db_name="wt_2244",
            extra={"worktree_path": str(self.wt_path)},
        )
        overlay = _BlockingDbImportOverlay()

        with (
            patch("teatree.core.runners.worktree_provision._setup_worktree_dir", return_value=None),
            patch("teatree.utils.db.db_exists", return_value=False),
            patch("teatree.core.provision.provision_timebox.resolve_step_timeout_seconds", return_value=0.1),
            patch("teatree.core.provision.provision_timebox.notify_user") as mock_notify,
        ):
            result = WorktreeProvisionRunner(worktree, overlay=overlay).run()
            overlay.release.set()

        assert result.ok is False
        assert overlay.db_import_calls == 1
        assert overlay.provision_steps_calls == 0
        assert mock_notify.called
