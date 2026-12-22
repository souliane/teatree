"""Tests for teatree.core.worktree.reconcile — state drift detector."""

import shutil
import subprocess
import tempfile
from contextlib import AbstractContextManager, ExitStack
from dataclasses import replace
from pathlib import Path
from typing import ClassVar, cast
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

import teatree.core.overlay_loader as overlay_loader_mod
import teatree.core.worktree.branch_classification as bc
from teatree.core.management.commands._workspace.cleanup import _fix_drift
from teatree.core.models import Ticket, Worktree
from teatree.core.models.merge_audit import MergeAudit
from teatree.core.models.merge_clear import MergeClear
from teatree.core.overlay import OverlayBase
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.worktree.reconcile import (
    _GLOBAL_DRIFT_KEY,
    DoneButUnmerged,
    Drift,
    DuplicateScope,
    EnvCacheDrift,
    MissingEnvCache,
    MissingWorktreeDir,
    UnpushedWork,
    UnresolvableOverlay,
    WorkStateScope,
    _collect_stale_worktree_dirs,
    _done_but_unmerged_for_ticket,
    _duplicate_scope_for_ticket,
    _unpushed_work_for_worktree,
    find_orphan_dbs,
    reconcile_all,
    reconcile_ticket,
)
from teatree.core.worktree.worktree_env import write_env_cache
from teatree.utils import git
from tests.factories import merge_void
from tests.teatree_core.cleanup._shared import _GIT, _clean_env, _run_git
from tests.teatree_core.conftest import CommandOverlay

_COMMAND = {"test": CommandOverlay()}


def _provisions_under(tmp: str) -> AbstractContextManager[object]:
    return patch("teatree.core.worktree.venue_safe_registry.canonical_worktree_root", return_value=Path(tmp))


def _make_ghost(tmp: str, *, dir_name: str = "ticket-ghost") -> tuple[Ticket, Worktree, Path]:
    """A provisioned worktree whose overlay name is not registered anywhere.

    ``get_overlay_for_worktree`` raises ``ImproperlyConfigured`` for it, the
    same way a row for an overlay uninstalled in this environment does.
    """
    ticket_dir = Path(tmp) / dir_name
    ticket_dir.mkdir()
    wt_path = ticket_dir / "backend"
    wt_path.mkdir()
    ticket = Ticket.objects.create(overlay="t3-ghost", issue_url="https://ex.com/ghost")
    wt = Worktree.objects.create(
        overlay="t3-ghost",
        ticket=ticket,
        repo_path="backend",
        branch="ghost",
        db_name="",
        extra={"worktree_path": str(wt_path)},
        state=Worktree.State.PROVISIONED,
    )
    return ticket, wt, wt_path


class _PgUserOverlayProvisioning(ProvisioningHooks):
    def env_extra(self, worktree: Worktree) -> dict[str, str]:
        return {"POSTGRES_USER": "db_superuser", "POSTGRES_HOST": "localhost"}


class _PgUserOverlay(_PgUserOverlayProvisioning, CommandOverlay):
    """Overlay that connects to postgres as a non-default superuser role."""


def _make(tmp: str, *, db_name: str = "wt_99") -> tuple[Ticket, Worktree, Path]:
    ticket_dir = Path(tmp) / "ticket-99"
    ticket_dir.mkdir()
    wt_path = ticket_dir / "backend"
    wt_path.mkdir()
    ticket = Ticket.objects.create(overlay="test", issue_url="https://ex.com/99", variant="acme")
    wt = Worktree.objects.create(
        overlay="test",
        ticket=ticket,
        repo_path="backend",
        branch="feature",
        db_name=db_name,
        extra={"worktree_path": str(wt_path)},
        state=Worktree.State.PROVISIONED,
    )
    return ticket, wt, wt_path


class TestDriftDataclass(TestCase):
    def test_has_drift_false_for_empty(self) -> None:
        drift = Drift(ticket_pk=1)
        assert not drift.has_drift
        assert drift.format() == "(no drift)"

    def test_has_drift_true_with_any_finding(self) -> None:
        drift = Drift(ticket_pk=1, missing_env_caches=[MissingEnvCache(worktree_pk=5, cache_path=Path("/x"))])
        assert drift.has_drift
        assert "missing-env-cache" in drift.format()

    def test_work_state_findings_render_for_doctor(self) -> None:
        # workspace doctor surfaces the work-state findings via format().
        drift = Drift(
            ticket_pk=1,
            unpushed_work=[UnpushedWork(worktree_pk=5, branch="feature", shas=["abc feat: x"])],
            done_but_unmerged=[DoneButUnmerged(ticket_pk=1, branch="feature", reason="no merge audit")],
            duplicate_scopes=[DuplicateScope(issue_number="42", paths=[Path("/w/42-a"), Path("/w/42-b")])],
        )
        rendered = drift.format()
        assert drift.has_drift
        assert "unpushed-work: wt#5 feature" in rendered
        assert "done-but-unmerged: ticket#1 feature" in rendered
        assert "duplicate-scope: issue 42" in rendered

    def test_unpushed_probe_error_renders_reason(self) -> None:
        drift = Drift(
            ticket_pk=1, unpushed_work=[UnpushedWork(worktree_pk=5, branch="feature", probe_error="git boom")]
        )
        assert "probe inconclusive: git boom" in drift.format()


class TestReconcileTicket(TestCase):
    def test_detects_missing_env_cache(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
        ):
            ticket, _, _ = _make(tmp)
            drift = reconcile_ticket(ticket)
        assert len(drift.missing_env_caches) == 1
        assert drift.missing_env_caches[0].worktree_pk
        assert drift.has_drift

    def test_a_venue_with_no_docker_reports_the_containers_as_not_measured_instead_of_failing(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile.run_allowed_to_fail", side_effect=FileNotFoundError("docker")),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
        ):
            ticket, wt, _ = _make(tmp)
            Worktree.objects.filter(pk=wt.pk).update(state=Worktree.State.CREATED)
            drift = reconcile_ticket(ticket)

        assert drift.orphan_containers == []
        assert "not-measured: docker containers (this venue has no docker)" in drift.format()

    def test_a_row_recorded_on_a_main_clone_on_its_default_branch_is_named_with_the_command_that_removes_it(
        self,
    ) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
        ):
            ticket, wt, _ = _make(tmp)
            clone = Path(tmp) / "running"
            (clone / ".git").mkdir(parents=True)
            Worktree.objects.filter(pk=wt.pk).update(branch="main", extra={"worktree_path": str(clone)})
            rendered = reconcile_ticket(ticket).format()

        assert f"never-a-checkout: wt#{wt.pk} {clone} is a main clone on its default branch main" in rendered
        assert "workspace release-dead-rows --apply" in rendered

    def test_detects_env_cache_drift(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
        ):
            ticket, wt, _ = _make(tmp)
            spec = write_env_cache(wt)
            assert spec is not None
            # Tamper with the cache on disk.
            spec.path.chmod(0o644)
            spec.path.write_text("tampered\n", encoding="utf-8")
            drift = reconcile_ticket(ticket)
        assert len(drift.env_cache_drifts) == 1
        assert isinstance(drift.env_cache_drifts[0], EnvCacheDrift)

    def test_detects_missing_worktree_dir(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
            _provisions_under(tmp),
        ):
            ticket, wt, wt_path = _make(tmp)
            write_env_cache(wt)
            shutil.rmtree(wt_path)
            drift = reconcile_ticket(ticket)
        assert len(drift.missing_worktree_dirs) == 1
        assert isinstance(drift.missing_worktree_dirs[0], MissingWorktreeDir)

    def _reconciled_out_of_sight(self, *, provisions_under: str = "", hide_parent: bool = False) -> Drift:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
            _provisions_under(provisions_under or tmp),
        ):
            ticket, wt, wt_path = _make(tmp)
            write_env_cache(wt)
            if not hide_parent:
                shutil.rmtree(wt_path)
                return reconcile_ticket(ticket)
            wt_path.parent.chmod(0)
            try:
                return reconcile_ticket(ticket)
            finally:
                wt_path.parent.chmod(0o755)

    def test_a_checkout_outside_the_root_this_venue_provisions_into_is_not_called_missing(self) -> None:
        drift = self._reconciled_out_of_sight(provisions_under="/another/venue")

        assert drift.missing_worktree_dirs == []
        assert any("cannot see it" in line for line in drift.unmeasured)

    def test_a_checkout_behind_a_directory_that_cannot_be_read_is_not_called_missing(self) -> None:
        drift = self._reconciled_out_of_sight(hide_parent=True)

        assert drift.missing_worktree_dirs == []
        assert any("cannot see it" in line for line in drift.unmeasured)

    def test_detects_orphan_containers_when_worktree_torn_down(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch(
                "teatree.core.worktree.reconcile._find_docker_containers",
                return_value=["backend-wt99-web-1"],
            ),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
        ):
            ticket, wt, _ = _make(tmp)
            wt.state = Worktree.State.CREATED  # post-teardown
            wt.save()
            drift = reconcile_ticket(ticket)
        assert len(drift.orphan_containers) == 1
        assert drift.orphan_containers[0].name == "backend-wt99-web-1"

    def test_clean_state_reports_no_drift(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
        ):
            ticket, wt, _ = _make(tmp)
            write_env_cache(wt)
            drift = reconcile_ticket(ticket)
        assert not drift.has_drift


class TestStaleClonePathDrift(TestCase):
    """A ``clone_path`` that outlived its clone is drift the doctor names and repairs.

    Left in place it turns every redundancy probe below it into "could not read",
    which the emit record renders as "no unique commits" — the shape the judgment
    skill routes to DELETE.
    """

    def _patches(self) -> tuple[AbstractContextManager, ...]:
        return (
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
        )

    @staticmethod
    def _clone(workspace: Path) -> Path:
        clone = workspace / "backend"
        clone.mkdir(parents=True)
        subprocess.run(
            [_GIT, "init", "-q", "-b", "main", str(clone)], check=True, capture_output=True, env=_clean_env()
        )
        return clone

    def test_a_stale_clone_path_is_reported_and_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for ctx in self._patches():
                self.enterContext(ctx)
            workspace = Path(tmp) / "workspace"
            clone = self._clone(workspace)
            ticket, wt, _ = _make(tmp)
            wt.extra = {**wt.extra, "clone_path": str(Path(tmp) / "moved-away" / "backend")}
            wt.save(update_fields=["extra"])
            write_env_cache(wt)

            drift = reconcile_ticket(ticket)
            assert [f.worktree_pk for f in drift.stale_clone_paths] == [wt.pk]
            assert "stale-clone-path" in drift.format()

            with patch("teatree.core.management.commands._workspace.cleanup.clone_root", return_value=workspace):
                fixes = _fix_drift(drift)

            assert any(f"repaired clone_path wt#{wt.pk}" in line for line in fixes), fixes
            wt.refresh_from_db()
            assert wt.extra["clone_path"] == str(clone)

    def test_a_live_clone_path_is_not_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for ctx in self._patches():
                self.enterContext(ctx)
            clone = self._clone(Path(tmp) / "workspace")
            ticket, wt, _ = _make(tmp)
            wt.extra = {**wt.extra, "clone_path": str(clone)}
            wt.save(update_fields=["extra"])
            write_env_cache(wt)

            assert reconcile_ticket(ticket).stale_clone_paths == []


class TestReconcileMissingDbUsesWorktreePgUser(TestCase):
    """An existing DB reachable only as the overlay's role must not read as missing.

    The bug: ``db_exists`` connected with the bare process-env default
    ``POSTGRES_USER`` (``postgres`` — a role that need not exist), so a
    DB owned by a non-default superuser role reported missing for many
    tickets. ``doctor --fix`` then nudges a re-provision that drops the
    good DB. The reconciler must connect with the worktree's resolved role.
    """

    _OVERLAYS: ClassVar[dict[str, OverlayBase]] = {"test": _PgUserOverlay()}

    def _existing_only_as_superuser(self, db_name: str, *, user: str = "", **_: object) -> bool:
        # Mirrors the host: the DB exists, but only the overlay's role can see it.
        # The default ``postgres`` connection fails and yields no rows -> False.
        return user == "db_superuser" and db_name == "wt_99"

    def test_existing_db_not_reported_missing_when_owned_by_overlay_role(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=self._OVERLAYS),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", side_effect=self._existing_only_as_superuser),
        ):
            ticket, wt, _ = _make(tmp)
            write_env_cache(wt)
            drift = reconcile_ticket(ticket)
        assert drift.missing_dbs == []

    def test_genuinely_absent_db_still_reported_missing(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=self._OVERLAYS),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=False),
        ):
            ticket, wt, _ = _make(tmp)
            write_env_cache(wt)
            drift = reconcile_ticket(ticket)
        assert len(drift.missing_dbs) == 1
        assert drift.missing_dbs[0].db_name == "wt_99"


class TestReconcileUnresolvableOverlay(TestCase):
    """A row whose overlay is not installed here must not abort the sweep."""

    _PATCHES: ClassVar[tuple] = ()

    def _patches(self):
        return (
            patch.object(overlay_loader_mod, "_discover_overlays", return_value=_COMMAND),
            patch("teatree.core.worktree.reconcile._find_docker_containers", return_value=[]),
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value=set()),
            patch("teatree.core.worktree.reconcile.db_exists", return_value=True),
            patch("teatree.core.worktree.reconcile.find_orphan_dbs", return_value=[]),
        )

    def test_records_unresolvable_overlay_instead_of_raising(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for ctx in self._patches():
                self.enterContext(ctx)
            ticket, wt, _ = _make_ghost(tmp)
            drift = reconcile_ticket(ticket)
        assert len(drift.unresolvable_overlays) == 1
        assert isinstance(drift.unresolvable_overlays[0], UnresolvableOverlay)
        assert drift.unresolvable_overlays[0].worktree_pk == wt.pk
        assert drift.unresolvable_overlays[0].overlay == "t3-ghost"
        assert drift.has_drift
        assert "unresolvable-overlay" in drift.format()

    def test_still_detects_missing_dir_for_unresolvable_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for ctx in self._patches():
                self.enterContext(ctx)
            self.enterContext(_provisions_under(tmp))
            ticket, _, wt_path = _make_ghost(tmp)
            shutil.rmtree(wt_path)
            drift = reconcile_ticket(ticket)
        assert len(drift.missing_worktree_dirs) == 1
        assert len(drift.unresolvable_overlays) == 1

    def test_reconcile_all_isolates_the_unresolvable_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for ctx in self._patches():
                self.enterContext(ctx)
            self.enterContext(_provisions_under(tmp))
            ghost_ticket, _, _ = _make_ghost(tmp)
            ok_ticket, ok_wt, ok_path = _make(tmp)
            write_env_cache(ok_wt)
            shutil.rmtree(ok_path)
            drifts = reconcile_all()
        # The ghost ticket is surfaced (unresolvable) AND the installed-overlay
        # ticket is still reconciled — the sweep no longer aborts on the ghost.
        assert ghost_ticket.pk in drifts
        assert ok_ticket.pk in drifts
        assert len(drifts[ok_ticket.pk].missing_worktree_dirs) == 1


class TestStaleWorktreeDirAttributionIsSegmentAnchored(TestCase):
    """Stale-dir attribution anchors the ticket-number on path segments (#WT-PR-D finding 17).

    ``/9`` must not match ``/90``: the pre-fix raw substring (``f"/{n}" in path``)
    mis-attributed an unrelated ticket-90 dir to ticket 9.
    """

    def _ticket9_with_wt(self) -> tuple[Ticket, Worktree]:
        ticket = Ticket.objects.create(issue_url="https://github.com/org/repo/issues/9")
        wt = Worktree.objects.create(
            ticket=ticket,
            repo_path="repo",
            branch="9-fix",
            extra={"worktree_path": "/ws/9-fix/repo"},
        )
        return ticket, wt

    def test_ticket90_dir_not_attributed_to_ticket9(self) -> None:
        ticket, wt = self._ticket9_with_wt()
        drift = Drift(ticket_pk=ticket.pk)
        foreign = "/ws/90-other/repo"  # belongs to ticket 90, not 9
        with (
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value={foreign}),
            patch("teatree.core.worktree.reconcile.resolve_clone_path", return_value=Path("/ws/repo")),
        ):
            _collect_stale_worktree_dirs(drift, [wt], ticket, Path("/ws"))

        assert drift.stale_worktree_dirs == []

    def test_genuine_ticket9_dir_is_attributed(self) -> None:
        ticket, wt = self._ticket9_with_wt()
        drift = Drift(ticket_pk=ticket.pk)
        genuine = "/ws/9-elsewhere/repo"  # a stale dir genuinely for ticket 9
        with (
            patch("teatree.core.worktree.reconcile._find_worktree_paths_on_disk", return_value={genuine}),
            patch("teatree.core.worktree.reconcile.resolve_clone_path", return_value=Path("/ws/repo")),
        ):
            _collect_stale_worktree_dirs(drift, [wt], ticket, Path("/ws"))

        assert len(drift.stale_worktree_dirs) == 1
        assert str(drift.stale_worktree_dirs[0].path) == genuine


# ── work-tracking-truth findings ────────────────────────


def _init_repo(tmp: Path) -> Path:
    """A bare origin + a work clone with one base commit on main pushed to origin."""
    remote = tmp / "remote.git"
    subprocess.run(
        [_GIT, "init", "-q", "--bare", "-b", "main", str(remote)],
        check=True,
        capture_output=True,
        env=_clean_env(),
    )
    work = tmp / "work"
    work.mkdir()
    _run_git("init", "-q", "-b", "main", cwd=work)
    _run_git("config", "user.email", "t@t", cwd=work)
    _run_git("config", "user.name", "t", cwd=work)
    _run_git("remote", "add", "origin", str(remote), cwd=work)
    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _run_git("add", "-A", cwd=work)
    _run_git("commit", "-q", "-m", "initial", cwd=work)
    _run_git("push", "-q", "origin", "main", cwd=work)
    _run_git("fetch", "-q", "origin", cwd=work)
    return work


def _branch_with_unpushed_commit(work: Path, branch: str, fname: str, subject: str) -> None:
    """Create ``branch`` off main with one committed-but-unpushed commit, then return to main."""
    _run_git("checkout", "-q", "-b", branch, "main", cwd=work)
    (work / fname).write_text("x\n", encoding="utf-8")
    _run_git("add", "-A", cwd=work)
    _run_git("commit", "-q", "-m", subject, cwd=work)
    _run_git("checkout", "-q", "main", cwd=work)


def _no_forge() -> AbstractContextManager[object]:
    """Stub the forge merge-state probe absent so only deterministic git content decides."""
    return patch.object(bc, "probe_host_cli", return_value="")


class TestUnpushedWorkFinding(TestCase):
    """A live worktree carrying commits absent from every remote is surfaced."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _wt(self, wt_path: Path, branch: str) -> Worktree:
        ticket = Ticket.objects.create(issue_url="https://github.com/org/repo/issues/7")
        return Worktree.objects.create(
            ticket=ticket, repo_path="repo", branch=branch, extra={"worktree_path": str(wt_path)}
        )

    def test_committed_unpushed_commit_is_flagged(self) -> None:
        work = _init_repo(self.tmp)
        _branch_with_unpushed_commit(work, "feature", "new.txt", "feat: unpushed work")
        _run_git("checkout", "-q", "feature", cwd=work)
        finding = _unpushed_work_for_worktree(self._wt(work, "feature"))
        assert isinstance(finding, UnpushedWork)
        assert finding.shas
        assert not finding.probe_error
        assert "feat: unpushed work" in finding.shas[0]

    def test_fully_pushed_worktree_is_not_flagged(self) -> None:
        work = _init_repo(self.tmp)  # HEAD == origin/main, nothing local
        assert _unpushed_work_for_worktree(self._wt(work, "main")) is None

    def test_non_git_dir_is_not_flagged(self) -> None:
        plain = self.tmp / "not-a-repo"
        plain.mkdir()
        assert _unpushed_work_for_worktree(self._wt(plain, "main")) is None

    def test_inconclusive_probe_is_a_finding_not_silent_pass(self) -> None:
        empty = self.tmp / "empty"
        empty.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=empty)  # a git worktree with an unresolvable HEAD
        finding = _unpushed_work_for_worktree(self._wt(empty, "main"))
        assert isinstance(finding, UnpushedWork)
        assert finding.probe_error
        assert not finding.shas


class TestDoneButUnmergedFinding(TestCase):
    """A ticket marked done whose branch never merged is surfaced (believe-done-what-isn't)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _done_ticket(self, branch: str, work: Path) -> tuple[Ticket, Worktree]:
        ticket = Ticket.objects.create(issue_url="https://github.com/org/repo/issues/8", state=Ticket.State.MERGED)
        wt = Worktree.objects.create(ticket=ticket, repo_path="repo", branch=branch, extra={"clone_path": str(work)})
        return ticket, wt

    def test_done_ticket_unmerged_branch_flagged(self) -> None:
        work = _init_repo(self.tmp)
        _branch_with_unpushed_commit(work, "feature", "ahead.txt", "feat: never merged")
        ticket, wt = self._done_ticket("feature", work)
        with _no_forge():
            finding = _done_but_unmerged_for_ticket(
                ticket, [wt], replace(WorkStateScope.per_ticket(), clone_workspace=self.tmp)
            )
        assert isinstance(finding, DoneButUnmerged)
        assert finding.branch == "feature"
        assert "unmerged commit" in finding.reason

    def _audited_done_ticket(self) -> tuple[Ticket, Worktree]:
        work = _init_repo(self.tmp)
        _branch_with_unpushed_commit(work, "feature", "ahead.txt", "feat: merged")
        ticket, wt = self._done_ticket("feature", work)
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=8,
            slug="org/repo",
            host_kind="github",
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        MergeAudit.objects.create(
            clear=clear, merged_sha="b" * 40, required_checks_status="green", repo_slug="org/repo"
        )
        return ticket, wt

    def test_done_ticket_with_merge_audit_not_flagged(self) -> None:
        ticket, wt = self._audited_done_ticket()
        with _no_forge():
            assert (
                _done_but_unmerged_for_ticket(
                    ticket, [wt], replace(WorkStateScope.per_ticket(), clone_workspace=self.tmp)
                )
                is None
            )

    def test_a_voided_merge_audit_no_longer_reads_as_merged(self) -> None:
        ticket, wt = self._audited_done_ticket()
        merge_void(slug="org/repo", pr_id=8, host_kind="github", tickets=[ticket])
        with _no_forge():
            finding = _done_but_unmerged_for_ticket(
                ticket, [wt], replace(WorkStateScope.per_ticket(), clone_workspace=self.tmp)
            )
        assert isinstance(finding, DoneButUnmerged)

    def test_done_ticket_upstream_branch_not_flagged(self) -> None:
        work = _init_repo(self.tmp)  # branch "main" is fully upstream (redundant)
        ticket, wt = self._done_ticket("main", work)
        with _no_forge():
            assert (
                _done_but_unmerged_for_ticket(
                    ticket, [wt], replace(WorkStateScope.per_ticket(), clone_workspace=self.tmp)
                )
                is None
            )

    def test_inconclusive_branch_probe_is_a_finding(self) -> None:
        work = _init_repo(self.tmp)  # branch does not exist → git cherry fails → inconclusive
        ticket, wt = self._done_ticket("ghost-branch", work)
        with _no_forge():
            finding = _done_but_unmerged_for_ticket(
                ticket, [wt], replace(WorkStateScope.per_ticket(), clone_workspace=self.tmp)
            )
        assert isinstance(finding, DoneButUnmerged)
        assert "inconclusive" in finding.reason

    def test_non_done_ticket_not_flagged(self) -> None:
        work = _init_repo(self.tmp)
        _branch_with_unpushed_commit(work, "feature", "ahead.txt", "feat: in progress")
        ticket = Ticket.objects.create(
            issue_url="https://github.com/org/repo/issues/8", state=Ticket.State.WORK_STARTED
        )
        wt = Worktree.objects.create(ticket=ticket, repo_path="repo", branch="feature", extra={"clone_path": str(work)})
        with _no_forge():
            assert (
                _done_but_unmerged_for_ticket(
                    ticket, [wt], replace(WorkStateScope.per_ticket(), clone_workspace=self.tmp)
                )
                is None
            )


class TestDuplicateScopeFinding(TestCase):
    """More than one worktree dir for the same issue scope is surfaced (blind-redo)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.wt_root = self.tmp / "wtroot"
        self.wt_root.mkdir()

    def _ticket(self, branch: str) -> Ticket:
        ticket = Ticket.objects.create(issue_url="https://github.com/org/repo/issues/42")
        ticket.extra = {"branch": branch}
        ticket.save()
        return ticket

    def test_two_worktree_dirs_for_one_issue_flagged(self) -> None:
        (self.wt_root / "42-first").mkdir()
        (self.wt_root / "42-second").mkdir()
        ticket = self._ticket("42-first")
        finding = _duplicate_scope_for_ticket(
            ticket, [], replace(WorkStateScope.per_ticket(), worktree_workspace=self.wt_root)
        )
        assert isinstance(finding, DuplicateScope)
        assert finding.issue_number == "42"
        assert any(p.name == "42-second" for p in finding.paths)

    def test_single_scope_not_flagged(self) -> None:
        (self.wt_root / "42-first").mkdir()
        ticket = self._ticket("42-first")
        assert (
            _duplicate_scope_for_ticket(
                ticket, [], replace(WorkStateScope.per_ticket(), worktree_workspace=self.wt_root)
            )
            is None
        )


class TestWorkspaceDoctorReportsWorkState(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.wt_root = self.tmp / "wtroot"
        (self.wt_root / "42-first").mkdir(parents=True)
        (self.wt_root / "42-second").mkdir()
        self.enterContext(patch("teatree.core.worktree.reconcile.worktree_root", return_value=self.wt_root))
        self.enterContext(patch("teatree.core.worktree.reconcile.clone_root", return_value=self.tmp))
        self.enterContext(patch("teatree.core.worktree.reconcile.find_orphan_dbs", return_value=[]))
        self.enterContext(_no_forge())

    def _done_ticket_with_unpushed_branch_and_two_folders(self) -> tuple[Ticket, Path]:
        work = _init_repo(self.tmp)
        _branch_with_unpushed_commit(work, "feature", "new.txt", "feat: unpushed")
        _run_git("checkout", "-q", "feature", cwd=work)
        ticket = Ticket.objects.create(
            issue_url="https://github.com/org/repo/issues/42", state=Ticket.State.MERGED, extra={"branch": "42-first"}
        )
        Worktree.objects.create(
            ticket=ticket,
            repo_path="repo",
            branch="feature",
            extra={"worktree_path": str(work), "clone_path": str(work)},
        )
        return ticket, work

    def _assert_doctor_lists_the_three_findings(self, *args: str) -> None:
        ticket, work = self._done_ticket_with_unpushed_branch_and_two_folders()
        args = tuple(str(ticket.pk) if arg == "<pk>" else arg for arg in args)

        report = "\n".join(cast("list[str]", call_command("workspace", "doctor", *args)))

        assert f"Ticket #{ticket.pk}:" in report
        assert "unpushed-work: wt#" in report
        assert f"done-but-unmerged: ticket#{ticket.pk} feature" in report
        assert "duplicate-scope: issue 42" in report
        assert git.commits_absent_from_all_remotes(str(work), "HEAD")

    def test_doctor_for_one_ticket_lists_unpushed_done_unmerged_and_duplicate_folders(self) -> None:
        self._assert_doctor_lists_the_three_findings("--ticket", "<pk>")

    def test_doctor_for_every_ticket_lists_unpushed_done_unmerged_and_duplicate_folders(self) -> None:
        self._assert_doctor_lists_the_three_findings()

    def test_doctor_reports_nothing_for_a_pushed_open_ticket_with_one_folder(self) -> None:
        work = _init_repo(self.tmp)
        (self.wt_root / "42-second").rmdir()
        ticket = Ticket.objects.create(issue_url="https://github.com/org/repo/issues/42", extra={"branch": "42-first"})
        Worktree.objects.create(ticket=ticket, repo_path="repo", branch="main", extra={"worktree_path": str(work)})

        report = "\n".join(cast("list[str]", call_command("workspace", "doctor", "--ticket", str(ticket.pk))))

        assert "unpushed-work" not in report
        assert "done-but-unmerged" not in report
        assert "duplicate-scope" not in report


class TestFindOrphanDbs(TestCase):
    """``find_orphan_dbs`` gives ``Drift.orphan_dbs`` a producer (leaked-DB detection).

    A teardown whose DB drop failed still deletes the Worktree row, so the ``wt_*``
    database is left referenced by nothing. The reconciler must surface it so
    ``workspace doctor`` can drop it, rather than let it leak forever.
    """

    def _listing(self, *db_names: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
        stdout = "".join(f"{name}\t1048576\t0\t0\t\n" for name in db_names)
        return subprocess.CompletedProcess(args=["psql"], returncode=returncode, stdout=stdout, stderr="")

    def _listed(self, listing: subprocess.CompletedProcess[str]) -> AbstractContextManager[object]:
        stack = ExitStack()
        stack.enter_context(patch("teatree.core.worktree.reconcile.shutil.which", return_value="/usr/bin/psql"))
        stack.enter_context(patch("teatree.ticket_database.database_reclaim.run_allowed_to_fail", return_value=listing))
        return stack

    def test_wt_db_with_no_worktree_row_is_orphan(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/org/repo/issues/1")
        Worktree.objects.create(ticket=ticket, repo_path="repo", branch="fix-1", db_name="wt_referenced")

        with self._listed(self._listing("wt_referenced", "wt_leaked", "template1")):
            orphans = find_orphan_dbs()

        assert [o.db_name for o in orphans or []] == ["wt_leaked"]

    def test_a_database_whose_name_carries_an_open_ticket_is_not_orphan(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/org/repo/issues/2")

        with self._listed(self._listing(f"wt_{ticket.pk}")):
            assert find_orphan_dbs() == []

    def test_no_psql_client_yields_no_findings(self) -> None:
        with patch("teatree.core.worktree.reconcile.shutil.which", return_value=None):
            assert find_orphan_dbs() == []

    def test_reconcile_all_surfaces_orphan_db_under_global_key(self) -> None:
        with self._listed(self._listing("wt_leaked")):
            drifts = reconcile_all()

        assert _GLOBAL_DRIFT_KEY in drifts
        assert [o.db_name for o in drifts[_GLOBAL_DRIFT_KEY].orphan_dbs] == ["wt_leaked"]

    def test_a_server_that_cannot_be_listed_is_reported_not_measured(self) -> None:
        with self._listed(self._listing(returncode=2)):
            drifts = reconcile_all()

        assert "not-measured: leaked worktree databases" in drifts[_GLOBAL_DRIFT_KEY].format()
