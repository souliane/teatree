import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.config import clone_root, worktree_root
from teatree.core.cleanup import process_table
from teatree.core.cleanup.peer_tables import DIRECTORY_NAME
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.factory.report import ReportKind
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.core.retention import scratch, workspace_scratch
from teatree.core.retention.run_scratch_sweep import RunScratchSweepResult
from teatree.core.retention.scratch import ScratchSweepPlan
from teatree.core.retention.workspace_scratch import sweep_workspace_scratch
from teatree.loop import mechanical_artifacts
from teatree.loop.mechanical_plan import FreePlan
from tests._git_repo import make_git_repo, run_git
from tests._process_table_venue import child_working_in, pod_venue


def _age(path: Path, *, days: float) -> None:
    stamp = timezone.now().timestamp() - days * 86400
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def _scratch(root: Path, name: str, *, days: float) -> Path:
    entry = root / name
    entry.write_bytes(b"x" * 16)
    _age(entry, days=days)
    return entry


def _age_tree(path: Path, *, days: float) -> None:
    for node in sorted(path.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        _age(node, days=days)
    _age(path, days=days)


class WorkspaceRootSweepTests(TestCase):
    """Agent scratch entries at the workspace root are pruned so they cannot use up the volume's inodes."""

    def setUp(self) -> None:
        self.root = clone_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.held = self.root / "held-by-a-slot"
        self.host_table = ProcessTable(paths=frozenset({self.held / "cwd"}), source="/host-proc")
        self.enterContext(patch.object(scratch, "read_process_table", side_effect=lambda: self.host_table))
        self.enterContext(patch.dict(os.environ, {"FACTORY_ROLE": "worker"}))

    def _stale_dir(self, name: str) -> Path:
        path = self.root / name
        (path / "sub").mkdir(parents=True)
        (path / "sub" / "agent.log").write_text("x", encoding="utf-8")
        _age_tree(path, days=4)
        return path

    def _box(self) -> dict[str, Path]:
        box = {name: self._stale_dir(name) for name in ("r92a", ".tmp-663", "held-by-a-slot")}
        box["probe.log"] = _scratch(self.root, "probe.log", days=4)
        fresh = self._stale_dir("t770v")
        (fresh / "sub" / "agent.log").write_text("written now", encoding="utf-8")
        box["t770v"] = fresh
        make_git_repo(self.root / "bt" / "test_one" / "repo")
        _age_tree(self.root / "bt", days=4)
        box["bt"] = self.root / "bt"
        make_git_repo(self.root / "example-product")
        _age_tree(self.root / "example-product", days=4)
        box["example-product"] = self.root / "example-product"
        checkout = worktree_root() / "ticket-1" / "repo"
        (checkout / "node_modules").mkdir(parents=True)
        _age_tree(self.root / worktree_root().relative_to(self.root).parts[0], days=4)
        box["t3-workspaces"] = checkout
        return box

    def test_a_dry_run_names_what_goes_and_the_pass_removes_only_that(self) -> None:
        box = self._box()

        planned = sweep_workspace_scratch(retention_days=3, apply=False)
        assert [name for name in box if not box[name].exists()] == [], "a dry run deletes nothing"
        applied = sweep_workspace_scratch(retention_days=3, apply=True)

        expected = {str(box[name]) for name in ("r92a", ".tmp-663", "probe.log")}
        assert {entry.path for entry in planned.candidates} == expected
        assert applied.applied
        assert not any(Path(path).exists() for path in expected)
        for kept in ("held-by-a-slot", "t770v", "bt", "example-product", "t3-workspaces"):
            assert box[kept].exists(), kept
        reasons = {entry.path: entry.reason for entry in planned.entries}
        assert reasons[str(box["bt"])] == "holds a git repository"
        assert reasons[str(box["held-by-a-slot"])] == "open by a live process"

    def test_an_unreadable_host_process_table_removes_nothing(self) -> None:
        box = self._box()
        self.host_table = ProcessTable(paths=frozenset(), source="", gaps=("no host process table",))

        plan = sweep_workspace_scratch(retention_days=3, apply=True)

        assert plan.refused
        assert box["r92a"].exists()

    def test_a_person_s_machine_never_deletes_its_workspace_root(self) -> None:
        box = self._box()

        with patch.dict(os.environ, {"FACTORY_ROLE": ""}):
            plan = sweep_workspace_scratch(retention_days=3, apply=True)

        assert plan.refused
        assert box["r92a"].exists()

    def test_a_backlog_is_removed_in_bounded_batches_that_resume(self) -> None:
        stale = [self._stale_dir(f"s{index}") for index in range(3)]

        with patch.object(workspace_scratch, "WORKSPACE_REMOVALS_PER_PASS", 2):
            first = sweep_workspace_scratch(retention_days=3, apply=True)
            assert sum(path.exists() for path in stale) == 1
            sweep_workspace_scratch(retention_days=3, apply=True, start_after=first.last_checked_path)

        assert first.stopped_early
        assert first.probe_gap.startswith("removal cap of 2 per pass reached;")
        assert not any(path.exists() for path in stale)

    def test_removals_run_niced_so_a_backlog_never_starves_live_work(self) -> None:
        stale = self._stale_dir("r92a")

        with patch.object(workspace_scratch, "run_allowed_to_fail", wraps=workspace_scratch.run_allowed_to_fail) as run:
            sweep_workspace_scratch(retention_days=3, apply=True)

        assert not stale.exists()
        assert run.call_args.args[0][:3] == [shutil.which("nice"), "-n", "19"]

    def test_a_bare_repository_or_mirror_is_kept_at_the_root_or_nested_while_plain_scratch_goes(self) -> None:
        plain = self._stale_dir("r92a")
        top = make_git_repo(self.root / "remote.git", bare=True)
        nested = make_git_repo(self.root / "rv9347" / "deep" / "mirror.git", bare=True)
        for path in (top, self.root / "rv9347"):
            _age_tree(path, days=4)
        self.host_table = ProcessTable(paths=frozenset(), source="/host-proc")

        plan = sweep_workspace_scratch(retention_days=3, apply=True)

        assert not plain.exists(), "control: plain stale scratch beside them goes"
        assert (top / "HEAD").exists()
        assert (nested / "HEAD").exists()
        reasons = {entry.path: entry.reason for entry in plan.entries}
        assert reasons[str(top)] == reasons[str(self.root / "rv9347")] == "holds a git repository"

    def test_a_backlog_capped_pass_says_so_and_the_loop_resumes_from_its_cursor(self) -> None:
        stale = [self._stale_dir(f"s{index}") for index in range(3)]
        empty = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        marker = ResourcePressureMarker.load()
        plan = FreePlan(resource="artifacts")
        with (
            patch.object(workspace_scratch, "WORKSPACE_REMOVALS_PER_PASS", 2),
            patch.object(mechanical_artifacts, "sweep_scratch", return_value=empty),
            patch.object(mechanical_artifacts, "sweep_run_scratch", return_value=RunScratchSweepResult()),
        ):
            mechanical_artifacts._sweep_worker_scratch(plan, marker=marker, deadline=time.monotonic() + 60)
            assert "removal cap of 2 per pass reached" in plan.render()
            assert "pass budget exhausted" not in plan.render()
            assert ResourcePressureMarker.load().scratch_workspace_cursor
            mechanical_artifacts._sweep_worker_scratch(plan, marker=marker, deadline=time.monotonic() + 60)

        assert not any(path.exists() for path in stale)
        assert ResourcePressureMarker.load().scratch_workspace_cursor == ""

    def test_a_venue_without_a_process_table_alerts_once_per_worker_and_removes_nothing(self) -> None:
        stale = self._stale_dir("r92a")
        process_table.report_blind_once.cache_clear()
        self.addCleanup(process_table.report_blind_once.cache_clear)
        self.host_table = ProcessTable(paths=frozenset(), source="", gaps=("no host process table",))

        with patch.object(process_table, "report") as alert:
            first = sweep_workspace_scratch(retention_days=3, apply=True)
            second = sweep_workspace_scratch(retention_days=3, apply=True)
            sweep_workspace_scratch(retention_days=3, apply=False)

        assert first.refused
        assert second.refused
        assert stale.exists()
        assert alert.call_count == 1
        assert alert.call_args.args == (ReportKind.RECLAIM_UNSIGHTED,)


class PodVenueWorkspaceSweepTests(TestCase):
    """On the cluster the sweep runs in a pod with no host table: it reads the pod's own processes and its peers'."""

    def setUp(self) -> None:
        self.root = clone_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.enterContext(patch.dict(os.environ, {"FACTORY_ROLE": "worker"}))
        marker = Path(self.enterContext(tempfile.TemporaryDirectory())) / ".dockerenv"
        self.enterContext(pod_venue(venue=Path("/proc"), marker=marker))

    def _aged_dir(self, name: str) -> Path:
        path = self.root / name
        (path / "sub").mkdir(parents=True)
        (path / "sub" / "agent.log").write_text("x", encoding="utf-8")
        _age_tree(path, days=4)
        return path

    def _aged_repo(self, name: str, *, uncommitted: bool = False, unpushed: bool = False) -> Path:
        repo = make_git_repo(self.root / name)
        if unpushed:
            remote = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "remote.git", bare=True)
            run_git(repo, "remote", "add", "origin", str(remote))
            run_git(repo, "push", "-q", "origin", "main")
            run_git(repo, "commit", "-q", "--allow-empty", "-m", "local only")
        if uncommitted:
            (repo / "wip.txt").write_text("not committed", encoding="utf-8")
        _age_tree(repo, days=4)
        return repo

    def test_a_pod_deletes_the_leftover_no_process_uses_and_keeps_every_other_entry_with_its_reason(self) -> None:
        leftover = self._aged_dir("leftover")
        worked_in = self._aged_dir("worked-in")
        uncommitted = self._aged_repo("uncommitted", uncommitted=True)
        unpushed = self._aged_repo("unpushed", unpushed=True)

        with child_working_in(worked_in), patch.object(process_table, "report") as alert:
            plan = sweep_workspace_scratch(retention_days=3, apply=True)

        assert not plan.refused
        assert not leftover.exists()
        assert [path.exists() for path in (worked_in, uncommitted, unpushed)] == [True, True, True]
        reasons = {entry.path: entry.reason for entry in plan.entries}
        assert reasons[str(worked_in)] == "open by a live process"
        assert reasons[str(uncommitted)] == reasons[str(unpushed)] == "holds a git repository"
        alert.assert_not_called()

    def test_the_directory_the_pods_publish_their_tables_to_is_never_scratch_however_old(self) -> None:
        tables = self.root / DIRECTORY_NAME
        tables.mkdir()
        _age_tree(tables, days=4)

        plan = sweep_workspace_scratch(retention_days=3, apply=True)

        assert tables.is_dir()
        assert {entry.path: entry.reason for entry in plan.entries}[str(tables)] == "protected path"
