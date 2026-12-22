"""Artifact eviction is its OWN job, reachable without disk pressure.

The reclaim loses nothing at any fullness, so gating it on the disk-CRIT band only
delayed it — and that band could never fire anyway while the scanner measured the
container's rootfs. These tests pin the decoupling: the sweep emits on a healthy box,
routes to its own mechanical handler, and stamps a marker field the destructive
ladder's anti-thrash gate does not read.
"""

import datetime as _dt
import os
import tempfile
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree import paths
from teatree.core.cleanup.artifact_eviction import ArtifactEvictionPlan
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.cleanup.reclaim_pressure import ARTIFACT_IDLE_DAYS
from teatree.core.factory.report import ReportKind
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing, Ticket, Worktree
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.core.notify_types import DELIVERED, NotifyKind, NotifyOutcome, NotifyReason, blocked
from teatree.core.retention.run_scratch_sweep import RunScratchSweepResult, sweep_run_scratch
from teatree.core.retention.scratch import SCRATCH_RETENTION_DAYS, ScratchSweepPlan
from teatree.core.retention.workspace_scratch import WORKSPACE_SCRATCH_RETENTION_DAYS
from teatree.core.tasks import TeardownDispatch
from teatree.loop.dispatch import dispatch
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.mechanical_plan import GIB, persist_plan
from teatree.loop.scanners.artifact_eviction import ArtifactEvictionScanner
from teatree.loop.scanners.resource_pressure import ResourcePressureScanner, ResourceReading
from teatree.loops.dream.transcript_files import TranscriptRoots
from teatree.loops.dream.transcript_retention import TRANSCRIPT_RETENTION_DAYS
from teatree.loops.timer_chains import TICK_DEADLINE_SECONDS
from teatree.task_queues import tasks_setting
from teatree.utils.git_containment import keying
from teatree.utils.git_containment.mirror import Mirror, MirrorRoot
from tests._allocated_space import allocated_space
from tests._test_home import home_under

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_PRESSURE = "teatree.loop.scanners.resource_pressure"
_REGISTRY = "teatree.core.cleanup.checkout_registry"
_SWEEP = "teatree.loop.mechanical_artifacts"
_CONSUMERS = "teatree.loop.disk_consumers"
_LINEAGE = "teatree.agents.session_lineage"
_QUIET = "33333333-3333-4333-8333-333333333333"
_SIGNAL = "resource.artifacts_reclaimable"
_IDLE_DATABASES_REFUSED = "REFUSED idle database reclaim: process probe unsighted — peer-a"


@pytest.fixture(autouse=True)
def _no_real_env_root(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sweep here also runs the orphan env-dir reaper, which must never see the runner's real root."""
    empty = tmp_path_factory.mktemp("env-root")
    monkeypatch.setattr(paths, "auto_isolated_worktrees_dir", lambda: empty)


class ReachableWithoutDiskPressureTests(TestCase):
    """THE decoupling. A healthy box still reclaims; the pressure scanner stays silent."""

    def test_the_sweep_emits_while_the_pressure_ladder_says_nothing(self) -> None:
        with patch(
            f"{_PRESSURE}.measure_resources",
            return_value=ResourceReading(disk_free_gb=400.0, ram_avail_gb=64.0),
        ):
            pressure = ResourcePressureScanner().scan()
        artifacts = ArtifactEvictionScanner().scan()

        assert pressure == [], "400 GB free and 64 GB RAM is not a pressure event"
        assert [signal.kind for signal in artifacts] == [_SIGNAL]

    def test_the_signal_names_the_retention_window_and_carries_only_the_free_space_reading(self) -> None:
        (signal,) = ArtifactEvictionScanner().scan()

        assert f"idle over {ARTIFACT_IDLE_DAYS:.1f}d" in signal.summary
        assert set(signal.payload) == {"free_gb", "inodes_free_percent"}


class AFailedSweepIsReportedNotSilentTests(TestCase):
    def test_an_unloadable_marker_reaches_the_tick_error_surface(self) -> None:
        with patch.object(ResourcePressureMarker, "load", side_effect=RuntimeError("db gone")):
            _, signals, error = _run_job(_ScannerJob(scanner=ArtifactEvictionScanner(), overlay=""))
        assert (signals, error) == ([], "RuntimeError: db gone")


class CadenceTests(TestCase):
    def test_a_recent_sweep_short_circuits_the_scan(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_artifact_sweep_at = timezone.now()
        marker.save(update_fields=["last_artifact_sweep_at"])

        assert ArtifactEvictionScanner(cadence_minutes=30).scan() == []

    def test_an_elapsed_cadence_emits_again(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_artifact_sweep_at = timezone.now() - _dt.timedelta(minutes=31)
        marker.save(update_fields=["last_artifact_sweep_at"])

        assert [s.kind for s in ArtifactEvictionScanner(cadence_minutes=30).scan()] == [_SIGNAL]

    def test_the_pressure_ladders_own_stamp_does_not_gate_this_sweep(self) -> None:
        """``last_freed_at`` is the destructive ladder's gate — reading it here would couple them."""
        marker = ResourcePressureMarker.load()
        marker.last_freed_at = timezone.now()
        marker.save(update_fields=["last_freed_at"])

        assert [s.kind for s in ArtifactEvictionScanner().scan()] == [_SIGNAL]

    def test_pressure_shortens_artifact_cadence_without_running_every_tick(self) -> None:
        marker = SimpleNamespace(
            last_artifact_sweep_at=timezone.now() - _dt.timedelta(minutes=6),
            last_disk_free_gb=16.0,
        )
        scanner = ArtifactEvictionScanner(cadence_minutes=30)

        assert not scanner._cadence_blocks(marker)
        marker.last_artifact_sweep_at = timezone.now() - _dt.timedelta(minutes=2)
        assert scanner._cadence_blocks(marker)
        marker.last_artifact_sweep_at = timezone.now() - _dt.timedelta(minutes=6)
        marker.last_disk_free_gb = 30.0
        assert scanner._cadence_blocks(marker)


class WiringTests(TestCase):
    def test_the_signal_routes_to_its_own_mechanical_handler(self) -> None:
        actions = dispatch([ArtifactEvictionScanner().scan()[0]])
        assert len(actions) == 1
        assert (actions[0].kind, actions[0].zone) == ("mechanical", "sweep_artifacts")

    def test_the_handler_table_resolves_that_zone(self) -> None:
        from teatree.loop.mechanical import HANDLERS

        assert "sweep_artifacts" in HANDLERS

    def test_the_mini_loop_builds_the_job(self) -> None:
        from teatree.loops.resource_pressure.loop import _build_jobs

        scanners = [job.scanner for job in _build_jobs()]
        assert any(isinstance(scanner, ArtifactEvictionScanner) for scanner in scanners)
        assert any(isinstance(scanner, ResourcePressureScanner) for scanner in scanners)


class PressureDecayTests(TestCase):
    """The retention window is a CEILING the measured disk decays.

    A fixed window was the sweep's only size-relevant criterion, so a checkout some other
    process rewrote hourly was ineligible on every pass forever. These pin the whole path:
    the scanner carries the free-space reading, and the job hands the decayed
    value — ``None`` below the floor — to the planner.
    """

    def test_the_signal_carries_the_free_space_reading(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_disk_free_gb = 4.0
        marker.save(update_fields=["last_disk_free_gb"])

        payload = ArtifactEvictionScanner().scan()[0].payload

        assert payload["free_gb"] == pytest.approx(4.0)

    def test_below_the_critical_floor_age_stops_gating_the_planner(self) -> None:
        from teatree.loop import mechanical_artifacts

        with patch.object(mechanical_artifacts, "plan_artifact_eviction") as planner:
            mechanical_artifacts._surveyed_artifacts({"free_gb": 0.2})

        assert planner.call_args.kwargs["idle_days"] is None

    def test_a_volume_out_of_inodes_stops_age_gating_from_the_scanner_through_the_planner(self) -> None:
        from teatree.loop import mechanical_artifacts

        marker = ResourcePressureMarker.load()
        marker.last_disk_free_gb, marker.last_disk_inodes_free_percent = 200.0, 0.0
        marker.save(update_fields=["last_disk_free_gb", "last_disk_inodes_free_percent"])
        payload = ArtifactEvictionScanner().scan()[0].payload

        with patch.object(mechanical_artifacts, "plan_artifact_eviction") as planner:
            mechanical_artifacts._surveyed_artifacts(payload)

        assert planner.call_args.kwargs["idle_days"] is None
        marker.last_artifact_sweep_at = timezone.now() - _dt.timedelta(minutes=6)
        marker.save(update_fields=["last_artifact_sweep_at"])
        assert ArtifactEvictionScanner().scan(), "an inode shortage shortens the cadence"

    def test_a_comfortable_disk_hands_the_planner_the_shipped_window(self) -> None:
        from teatree.loop import mechanical_artifacts

        with patch.object(mechanical_artifacts, "plan_artifact_eviction") as planner:
            mechanical_artifacts._surveyed_artifacts({"free_gb": 200.0})

        assert planner.call_args.kwargs["idle_days"] == pytest.approx(ARTIFACT_IDLE_DAYS)

    def test_an_unmeasured_box_never_relaxes_the_window(self) -> None:
        """``last_disk_free_gb`` is ``None`` until the pressure scanner has run once."""
        from teatree.loop import mechanical_artifacts

        with patch.object(mechanical_artifacts, "plan_artifact_eviction") as planner:
            mechanical_artifacts._surveyed_artifacts({"free_gb": None})

        assert planner.call_args.kwargs["idle_days"] == pytest.approx(ARTIFACT_IDLE_DAYS)


class NoEnableFlagTests(TestCase):
    """The sweep is unconditional, and the absence of a switch is the design.

    A deletion is authorised by PROOF — rebuild inputs present, no live process, no symlink
    resolving at it, and an enumeration complete enough to say so — with anything unprovable
    kept silently. A flag in front of that proves nothing extra, and an off-by-default one
    only guarantees the reclaim never happens on the box that needed it.
    """

    def test_the_scanner_is_always_built(self) -> None:
        from teatree.loop.global_scanner_factories import _artifact_eviction_scanner

        assert _artifact_eviction_scanner() is not None


class MarkerCouplingTests(TestCase):
    """These pin the marker COUPLING: which field the sweep stamps, and whose plan it writes."""

    def test_the_sweep_stamps_its_own_field_and_never_the_ladders(self) -> None:
        """Stamping ``last_freed_at`` would rate-limit the real ladder — silently."""
        from teatree.loop.mechanical_artifacts import sweep_artifacts

        marker = ResourcePressureMarker.load()
        assert marker.last_freed_at is None, "the control: nothing has stamped it"

        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch(
                f"{_SWEEP}.sweep_scratch",
                return_value=ScratchSweepPlan(
                    root="/tmp", retention_days=1 / 6, entries=(), refused=True, probe_gap="unsighted"
                ),
            ),
        ):
            sweep_artifacts({})

        marker.refresh_from_db()
        assert marker.last_freed_at is None, "a loss-free sweep must not trip the anti-thrash gate"
        assert marker.last_artifact_sweep_at is not None

    def test_the_sweep_keeps_its_own_plan_and_never_clobbers_the_ladders(self) -> None:
        """One shared TextField meant only whichever pass ran last had a surviving account.

        The two run on different cadences on the same mini-loop, so the destructive
        ladder's record — including what its delete-time guard stopped, which is the whole
        point of reporting it — was overwritten by every 30-minute artifact sweep.
        """
        from teatree.loop.mechanical_artifacts import sweep_artifacts

        ladder_plan = "the destructive ladder's account of what it deleted"
        marker = ResourcePressureMarker.load()
        marker.last_plan = ladder_plan
        marker.save(update_fields=["last_plan"])

        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch(
                f"{_SWEEP}.sweep_scratch",
                return_value=ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), refused=True),
            ),
        ):
            sweep_artifacts({})

        marker.refresh_from_db()
        assert marker.last_plan == ladder_plan, "the artifact sweep overwrote the ladder's plan"
        assert "resource=artifacts" in marker.last_artifact_plan, marker.last_artifact_plan


class BoundedPassTests(TestCase):
    """A sweep that cannot finish must still consume its cadence, never retry every tick."""

    def test_the_attempt_is_stamped_before_the_survey_can_hang(self) -> None:
        from teatree.loop import mechanical_artifacts

        seen: list[object] = []

        def survey(*_args: object, **_kwargs: object) -> ArtifactEvictionPlan:
            seen.append(ResourcePressureMarker.load().last_artifact_sweep_at)
            return ArtifactEvictionPlan(refusal="control")

        with patch.object(mechanical_artifacts, "plan_artifact_eviction", side_effect=survey):
            mechanical_artifacts.sweep_artifacts({})

        assert seen, "control: the survey ran"
        assert seen[0] is not None, "a survey killed at the tick deadline would leave nothing stamped"

    def test_the_pass_runs_on_a_budget_well_inside_the_tick_deadline(self) -> None:
        from teatree.loop import mechanical_artifacts

        with patch.object(
            mechanical_artifacts, "plan_artifact_eviction", return_value=ArtifactEvictionPlan(refusal="control")
        ) as survey:
            mechanical_artifacts.sweep_artifacts({})

        budget = survey.call_args.kwargs["budget_seconds"]
        assert 0 < budget <= TICK_DEADLINE_SECONDS / 2

    def test_what_the_venue_excluded_is_recorded_in_the_plan(self) -> None:
        from teatree.loop import mechanical_artifacts

        excluded = (
            "worktree row #85 at /Users/someone/fix: skipped — outside /home/teatree/workspace",
            "worktree row #66 at /Users/someone/t3/x: resolved to /home/teatree/workspace/t3/x, the same directory",
        )
        with patch.object(
            mechanical_artifacts, "plan_artifact_eviction", return_value=ArtifactEvictionPlan(excluded=excluded)
        ):
            mechanical_artifacts.sweep_artifacts({})

        recorded = ResourcePressureMarker.load().last_artifact_plan
        assert "worktree row #85" in recorded
        assert "resolved to /home/teatree/workspace/t3/x" in recorded
        assert "not this venue's" not in recorded, "a row resolved to a venue checkout IS this venue's"


def _aged_run_dir(root: Path, name: str, *, payload: bytes = b"12345") -> Path:
    candidate = root / name
    candidate.mkdir()
    file = candidate / "payload"
    file.write_bytes(payload)
    old = time.time() - 4 * 60 * 60
    os.utime(file, (old, old))
    os.utime(candidate, (old, old))
    return candidate


def _sweeping_against(proc_root: Path) -> Callable[..., RunScratchSweepResult]:
    def sweep(scan_root: Path, *, deadline: float) -> RunScratchSweepResult:
        return sweep_run_scratch(scan_root, proc_root=proc_root, deadline=deadline)

    return sweep


@override_settings(TASKS=tasks_setting())
class _SweepFixture(TestCase):
    def setUp(self) -> None:
        from teatree.loop import mechanical_artifacts

        self.env_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, "auto_isolated_worktrees_dir", return_value=self.env_root))
        self.enterContext(patch(f"{_REGISTRY}.checkout_scan_roots", return_value=(self.workspace,)))
        self.enterContext(
            patch.object(
                mechanical_artifacts, "plan_artifact_eviction", return_value=ArtifactEvictionPlan(refusal="control")
            )
        )

    def _sweep(self) -> str:
        from teatree.loop.mechanical_artifacts import sweep_artifacts

        sweep_artifacts({})
        return ResourcePressureMarker.load().last_artifact_plan


class UnattendedHousekeepingTests(_SweepFixture):
    """The sweep is the unattended caller the teardown backlog and the env-dir reaper never had.

    Both ran only when an operator typed ``clean-all`` (or never: the drain had no caller),
    so a long-running factory accumulated terminal tickets' worktrees and orphan control-DB
    copies until the disk filled. The sweep already runs on its own cadence on a healthy disk.
    """

    def _orphan_env_dir(self) -> Path:
        owner = self.workspace / "merged-and-removed"
        env_dir = self.env_root / paths.isolated_slug(owner)
        (env_dir / "logs").mkdir(parents=True)
        (env_dir / "db.sqlite3").write_bytes(b"x" * 1024)
        paths.IsolatedEnvDir(env_dir).stamp_owner(owner)
        return env_dir

    def test_a_terminal_tickets_leftover_worktree_gets_its_teardown_queued(self) -> None:
        ticket = Ticket.objects.create(overlay="test")
        ticket.state = Ticket.State.MERGED
        ticket.save(update_fields=["state"])
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="org/repo", branch="b")

        plan = self._sweep()

        assert TeardownDispatch.outstanding_for(ticket.pk), "a merged ticket's worktree waited for an operator"
        assert "queued 1 teardown" in plan, plan

    def test_a_disk_under_its_target_drains_past_the_batch_limit(self) -> None:
        from teatree.loop.mechanical_artifacts import sweep_artifacts

        for index in range(TeardownDispatch.DRAIN_BATCH_LIMIT + 5):
            ticket = Ticket.objects.create(overlay="test")
            ticket.state = Ticket.State.IGNORED
            ticket.save(update_fields=["state"])
            Worktree.objects.create(ticket=ticket, overlay="test", repo_path="org/repo", branch=f"b{index}")

        reading = ResourceReading(disk_free_gb=50.0, ram_avail_gb=None)
        with patch(f"{_SWEEP}.measure_resources", return_value=reading):
            sweep_artifacts({"free_gb": 50.0})
        plan = ResourcePressureMarker.load().last_artifact_plan

        assert f"queued {TeardownDispatch.DRAIN_BATCH_LIMIT + 5} teardown(s) (disk under its target" in plan, plan

    def test_every_kept_env_dir_is_counted_under_its_reason(self) -> None:
        for name in ("first", "second"):
            (self.env_root / name / "logs").mkdir(parents=True)

        plan = self._sweep()

        assert "0 released, 0 failed, 2 kept" in plan, plan
        assert "kept 2: " in plan, plan

    def test_an_orphan_env_dir_is_released_on_a_healthy_disk(self) -> None:
        env_dir = self._orphan_env_dir()

        plan = self._sweep()

        assert not env_dir.exists(), plan
        assert "1 released" in plan, plan

    def test_a_dir_left_holding_only_salvage_is_not_counted_released_on_every_pass(self) -> None:
        env_dir = self._orphan_env_dir()
        bundle = env_dir / "unshipped-work" / "abc123" / "uncommitted.patch"
        bundle.parent.mkdir(parents=True)
        bundle.write_text("diff --git a/x b/x\n", encoding="utf-8")

        first = self._sweep()
        second = self._sweep()

        assert "1 released" in first, first
        assert "0 released" in second, second

    def test_a_failing_drain_still_lets_the_env_dir_reap_run(self) -> None:
        env_dir = self._orphan_env_dir()

        with patch.object(TeardownDispatch, "drain_terminal_backlog", side_effect=RuntimeError("db locked")):
            plan = self._sweep()

        assert not env_dir.exists()
        assert "teardown drain failed" in plan, plan

    def test_the_env_dir_walk_is_bounded_inside_the_tick(self) -> None:
        with patch(f"{_SWEEP}.reap_orphan_isolated_worktree_roots", return_value=[]) as reap:
            self._sweep()

        deadline = reap.call_args.kwargs["deadline"]
        assert 0 < deadline - time.monotonic() <= TICK_DEADLINE_SECONDS / 2

    def test_the_scheduled_sweep_reclaims_idle_live_database_copies(self) -> None:
        with patch(f"{_SWEEP}.reap_idle_isolated_databases", return_value=["RECLAIMED idle database copy"]) as idle:
            plan = self._sweep()

        assert idle.call_count == 1
        assert "RECLAIMED idle database copy" in plan

    def test_the_scheduled_sweep_runs_four_hour_worker_scratch_cleanup(self) -> None:
        result = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch(f"{_SWEEP}.sweep_scratch", return_value=result) as scratch,
            patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=result) as workspace,
        ):
            plan = self._sweep()

        assert [call.kwargs["configured_root"] for call in scratch.call_args_list] == ["/tmp", "/var/tmp"]
        assert all("retention_days" not in call.kwargs for call in (*scratch.call_args_list, workspace.call_args))
        assert pytest.approx(3.0) == SCRATCH_RETENTION_DAYS
        assert pytest.approx(3.0) == WORKSPACE_SCRATCH_RETENTION_DAYS
        assert workspace.call_args.kwargs["apply"] is True
        assert "worker scratch" in plan

    def _transcripts_sweep(self, store: Path, *, failing: bool = False) -> str:
        empty = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        roots = TranscriptRoots(projects_dir=self.workspace / "projects", run_sessions_dir=store)
        unreadable = RuntimeError("the control database is gone")
        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch.object(TranscriptRoots, "default", classmethod(lambda _cls: roots)),
            patch(f"{_SWEEP}.sweep_scratch", return_value=empty),
            patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=empty),
            patch(f"{_LINEAGE}.conversations_open_work_resumes", side_effect=unreadable) if failing else nullcontext(),
        ):
            return self._sweep()

    def _quiet_conversation(self, store: Path) -> Path:
        transcript = store / _QUIET / "-home-factory-workspace" / f"{_QUIET}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_bytes(b"12345")
        aged = time.time() - (TRANSCRIPT_RETENTION_DAYS + 1) * 86400
        os.utime(transcript, (aged, aged))
        return transcript

    def test_the_worker_pass_deletes_a_run_conversation_quiet_past_the_transcript_retention(self) -> None:
        store = self.workspace / "run-sessions"
        quiet = self._quiet_conversation(store)

        plan = self._transcripts_sweep(store)

        assert not quiet.exists()
        assert "1 transcript file(s) deleted" in plan

    def test_a_keep_set_that_cannot_be_read_deletes_nothing_and_the_pass_continues(self) -> None:
        store = self.workspace / "run-sessions"
        quiet = self._quiet_conversation(store)

        plan = self._transcripts_sweep(store, failing=True)

        assert quiet.exists()
        assert "FAILED transcript sweep — see logs" in plan
        assert "- worker scratch " in plan

    def test_the_transcript_sweep_spends_only_its_own_budget_and_the_later_lanes_still_run(self) -> None:
        store = self.workspace / "run-sessions"
        quiet = self._quiet_conversation(store)

        with patch(f"{_SWEEP}.SWEEP_BUDGET_SECONDS", 0.0):
            plan = self._transcripts_sweep(store)

        assert quiet.exists()
        assert "- worker scratch " in plan

    def test_only_the_worker_pass_reaps_idle_unregistered_checkouts_past_the_artifact_window(self) -> None:
        empty = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        for role, called in (("worker", True), ("admin", False)):
            with (
                self.subTest(role=role),
                patch.dict(os.environ, {"FACTORY_ROLE": role}),
                patch(f"{_SWEEP}.sweep_scratch", return_value=empty),
                patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=empty),
                patch(f"{_SWEEP}.reap_orphan_raw_worktrees", return_value=["Reaped orphan worktree: x"]) as reap,
                patch(f"{_SWEEP}.read_process_table", return_value=ProcessTable(frozenset(), "/host-proc")),
            ):
                plan = self._sweep()

            assert reap.called is called
            if called:
                assert reap.call_args.kwargs["idle_days"] == pytest.approx(2.0)
                assert "REAP idle unregistered checkouts: 1 removed, 0 kept" in plan

    def test_without_the_host_table_the_unregistered_reap_refuses_and_alerts_once(self) -> None:
        from teatree.core.cleanup import process_table

        empty = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        blind = ProcessTable(frozenset(), "", ("containerised with no host process table at /host-proc",))
        process_table.report_blind_once.cache_clear()
        self.addCleanup(process_table.report_blind_once.cache_clear)
        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch(f"{_SWEEP}.sweep_scratch", return_value=empty),
            patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=empty),
            patch(f"{_SWEEP}.reap_orphan_raw_worktrees") as reap,
            patch(f"{_SWEEP}.read_process_table", return_value=blind),
            patch.object(process_table, "report") as alert,
        ):
            first = self._sweep()
            self._sweep()

        reap.assert_not_called()
        assert alert.call_count == 1
        assert "SKIP idle unregistered checkouts — containerised with no host process table" in first

    def test_the_worker_pass_reaps_stale_workspace_root_scratch_and_keeps_its_cursor(self) -> None:
        from teatree.config import clone_root
        from teatree.core.cleanup.process_table import ProcessTable
        from teatree.core.retention import scratch

        stale = clone_root() / "r92a"
        stale.mkdir(parents=True)
        aged = time.time() - 4 * 86400
        os.utime(stale, (aged, aged))
        empty = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch(f"{_SWEEP}.sweep_scratch", return_value=empty),
            patch.object(scratch, "read_process_table", return_value=ProcessTable(frozenset(), "/host-proc")),
        ):
            plan = self._sweep()

        assert not stale.exists(), plan
        assert f"worker scratch {clone_root()}: reclaimed" in plan

    def _synthetic_proc(self) -> Path:
        pid = self.workspace / "proc" / "123"
        pid.mkdir(parents=True)
        (pid / "cwd").symlink_to(self.workspace)
        (pid / "cmdline").write_bytes(b"sleep\x001\x00")
        (pid / "environ").write_bytes(b"")
        return pid.parent

    def _run_scratch_root(self, name: str) -> Path:
        root = self.workspace / name
        root.mkdir()
        return root.resolve()

    def _worker_sweep(
        self,
        roots: tuple[Path, ...],
        *,
        run_scratch: Callable[..., RunScratchSweepResult] | list[RunScratchSweepResult | Exception],
        role: str = "worker",
    ) -> tuple[str, MagicMock]:
        generic = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        environment = {"FACTORY_ROLE": role, "FACTORY_DISPOSABLE_CHECKOUT_ROOTS": os.pathsep.join(map(str, roots))}
        with (
            patch.dict(os.environ, environment),
            patch(f"{_SWEEP}.sweep_run_scratch", side_effect=run_scratch) as run_scratch_sweep,
            patch(f"{_SWEEP}.sweep_scratch", return_value=generic),
        ):
            plan = self._sweep()
        return plan, run_scratch_sweep

    def test_worker_sweep_reclaims_old_run_scratch_and_reports_bytes(self) -> None:
        root = self._run_scratch_root("run-scratch")
        payload = b"12345"
        candidate = _aged_run_dir(root, "t3-verify-gates-abcdefgh", payload=payload)
        freed = allocated_space(candidate)

        with patch(f"{_SWEEP}.persist_plan", wraps=persist_plan) as persisted:
            plan, _ = self._worker_sweep((root,), run_scratch=_sweeping_against(self._synthetic_proc()))

        free_plan = persisted.call_args.args[1]
        assert not candidate.exists()
        assert f"run scratch: freed {freed} bytes" in plan
        assert free_plan.reclaimed_gb == pytest.approx(freed / GIB)
        assert free_plan.reclaimed_gb > 0

    def test_a_service_that_is_not_the_worker_leaves_run_scratch_untouched(self) -> None:
        root = self._run_scratch_root("run-scratch")
        proc_sweep = _sweeping_against(self._synthetic_proc())
        for role in ("admin", ""):
            candidate = _aged_run_dir(root, "t3-verify-gates-abcdefgh")
            with self.subTest(role=role):
                _, run_scratch_sweep = self._worker_sweep((root,), run_scratch=proc_sweep, role=role)

                run_scratch_sweep.assert_not_called()
                assert candidate.is_dir()
            self._worker_sweep((root,), run_scratch=proc_sweep)
            assert not candidate.exists(), "control: the worker role removes the same directory"

    def test_a_failing_run_scratch_sweep_is_reported_and_the_pass_continues(self) -> None:
        first, second = self._run_scratch_root("first"), self._run_scratch_root("second")

        plan, _ = self._worker_sweep(
            (first, second), run_scratch=[RuntimeError("boom"), RunScratchSweepResult(freed_bytes=7, removed=1)]
        )

        assert f"FAILED run scratch {first} — see logs" in plan
        assert f"run scratch: freed 7 bytes across 1 dirs at {second}" in plan
        assert "- worker scratch " in plan, "the generic scratch sweep after it still ran"

    def test_a_run_scratch_refusal_is_reported_and_keeps_the_directory(self) -> None:
        root = self._run_scratch_root("run-scratch")
        candidate = _aged_run_dir(root, "t3-verify-gates-abcdefgh")
        empty_proc = self.workspace / "empty-proc"
        empty_proc.mkdir()

        plan, _ = self._worker_sweep((root,), run_scratch=_sweeping_against(empty_proc))

        assert f"SKIP run scratch {root} — process table has no numeric pids" in plan
        assert candidate.is_dir()
        self._worker_sweep((root,), run_scratch=_sweeping_against(self._synthetic_proc()))
        assert not candidate.exists(), "control: a readable process table removes the same directory"

    def test_an_exhausted_budget_defers_the_remaining_run_scratch_roots(self) -> None:
        first, second = self._run_scratch_root("first"), self._run_scratch_root("second")
        now = [0.0]

        def slow_first_root(_scan_root: Path, *, deadline: float) -> RunScratchSweepResult:
            now[0] = deadline + 1
            return RunScratchSweepResult()

        with patch.object(time, "monotonic", side_effect=lambda: now[0]):
            plan, run_scratch_sweep = self._worker_sweep((first, second), run_scratch=slow_first_root)

        assert f"run scratch: freed 0 bytes across 0 dirs at {first}" in plan
        assert "DEFER run scratch — pass budget exhausted" in plan
        assert [call.args[0] for call in run_scratch_sweep.call_args_list] == [first]

    def test_a_service_that_is_not_the_worker_never_sweeps_scratch(self) -> None:
        for role in ("admin", ""):
            with (
                self.subTest(role=role),
                patch.dict(os.environ, {"FACTORY_ROLE": role}),
                patch(f"{_SWEEP}.sweep_scratch") as scratch,
            ):
                self._sweep()

            scratch.assert_not_called()

    def test_the_scheduled_sweep_persists_each_root_cursor_for_the_next_tick(self) -> None:
        partial = ScratchSweepPlan(
            root="/tmp",
            retention_days=1 / 6,
            entries=(),
            applied=True,
            probe_gap="pass budget exhausted; 1 entry(ies) deferred",
            last_checked_path="/tmp/b-young",
            stopped_early=True,
        )
        complete = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch(f"{_SWEEP}.sweep_scratch", side_effect=[partial, complete, complete, complete]) as scratch,
        ):
            self._sweep()
            marker = ResourcePressureMarker.load()
            assert marker.scratch_tmp_cursor == "/tmp/b-young"
            self._sweep()

        assert scratch.call_args_list[2].kwargs["start_after"] == "/tmp/b-young"
        assert ResourcePressureMarker.load().scratch_tmp_cursor == ""


class ShippingCopiesTests(_SweepFixture):
    """The worker's bare copy of each forge repository gains a pack per push and is never repacked."""

    def _home(self, role: str) -> MirrorRoot:
        home = home_under(Path(self.enterContext(tempfile.TemporaryDirectory())))
        empty = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True)
        settings = {"FACTORY_ROLE": role, "HOME": str(home), keying.CWD_ROOT_SETTING: str(home.parent / "workspace")}
        self.enterContext(patch.dict(os.environ, settings))
        self.enterContext(patch(f"{_SWEEP}.sweep_scratch", return_value=empty))
        self.enterContext(patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=empty))
        self.enterContext(patch(f"{_SWEEP}.reap_orphan_raw_worktrees", return_value=[]))
        self.enterContext(patch(f"{_SWEEP}.read_process_table", return_value=ProcessTable(frozenset(), "/host-proc")))
        return MirrorRoot.establish()

    @staticmethod
    def _copy(root: MirrorRoot, repository: str, *, idle_days: float) -> Path:
        key = Mirror.key_of(repository)
        (copy := root.path / f"{key}.git").mkdir()
        (lock := root.path / f"{key}.lock").touch()
        aged = time.time() - idle_days * 86400
        os.utime(lock, (aged, aged))
        return copy

    def test_the_worker_pass_removes_a_copy_idle_a_week_and_keeps_one_used_since(self) -> None:
        root = self._home("worker")
        idle = self._copy(root, "acme/old", idle_days=8)
        used = self._copy(root, "acme/busy", idle_days=1)

        plan = self._sweep()

        assert not idle.exists()
        assert used.is_dir()
        assert "SWEEP shipping copies idle a week or left by interrupted work: 1 removed" in plan

    def test_a_pass_out_of_budget_defers_the_sweep_and_says_so(self) -> None:
        root = self._home("worker")
        idle = self._copy(root, "acme/old", idle_days=8)
        from teatree.loop.mechanical_artifacts import sweep_artifacts

        sweep_artifacts({"budget_seconds": 0})

        assert idle.is_dir()
        assert "DEFER shipping copies — pass budget exhausted" in ResourcePressureMarker.load().last_artifact_plan

    def test_no_other_role_touches_the_copies(self) -> None:
        root = self._home("admin")
        idle = self._copy(root, "acme/old", idle_days=8)

        plan = self._sweep()

        assert idle.is_dir()
        assert "shipping copies" not in plan


class ReclaimNoticeTests(_SweepFixture):
    """A low disk reclaim cannot fix is told to the owner as information, at most once per UTC day."""

    DAY_ONE = _dt.datetime(2026, 10, 28, 23, 59, 30, tzinfo=_dt.UTC)
    DAY_TWO = _dt.datetime(2026, 10, 29, 0, 0, 30, tzinfo=_dt.UTC)

    def setUp(self) -> None:
        super().setUp()
        marker = ResourcePressureMarker.load()
        marker.last_disk_free_gb = 16.0
        marker.save(update_fields=["last_disk_free_gb"])
        self.enterContext(
            patch(f"{_SWEEP}.reap_idle_isolated_databases", return_value=["REFUSED: probe unsighted for pid 4242"])
        )
        self.enterContext(patch(f"{_CONSUMERS}._docker_build_cache_bytes", return_value=None))
        self.enterContext(patch(f"{_CONSUMERS}._worktree_bytes", return_value=None))

    def _passes(self, readings: list[float], *, outcome: NotifyOutcome = DELIVERED, at: _dt.datetime | None = None):
        notify = patch(f"{_SWEEP}.notify_user_outcome", return_value=outcome)
        clock = patch("django.utils.timezone.now", return_value=at) if at else nullcontext()
        with notify as sent, clock:
            for free_gb in readings:
                reading = ResourceReading(disk_free_gb=free_gb, ram_avail_gb=None)
                with patch(f"{_SWEEP}.measure_resources", return_value=reading):
                    self._sweep()
        return sent

    def test_seven_passes_oscillating_around_the_floor_send_exactly_one_message(self) -> None:
        sent = self._passes([16, 30, 16, 30, 16, 30, 16])

        assert sent.call_count == 1

    def test_an_undeliverable_notice_is_not_retried_on_every_pass(self) -> None:
        sent = self._passes([16] * 7, outcome=blocked(NotifyReason.NO_MESSAGING_BACKEND))

        assert sent.call_count == 3

    def test_flapping_does_not_hand_an_undeliverable_notice_a_fresh_budget(self) -> None:
        sent = self._passes([16, 30, 16, 30, 16, 30, 16], outcome=blocked(NotifyReason.DELIVERY_FAILED))

        assert sent.call_count == 3

    def test_a_notice_the_pulled_surface_took_settles_the_day(self) -> None:
        sent = self._passes([16] * 5, outcome=blocked(NotifyReason.ROUTED_TO_PULL))

        assert sent.call_count == 1

    def test_pressure_that_persists_past_midnight_keeps_the_key_of_its_episode(self) -> None:
        first = self._passes([16] * 3, at=self.DAY_ONE)
        second = self._passes([16] * 3, at=self.DAY_TWO)

        keys = [call.kwargs["idempotency_key"] for call in (*first.call_args_list, *second.call_args_list)]
        assert keys == [f"resource-reclaim-blocked:{self.DAY_ONE.isoformat()}"] * 2

    def test_a_new_episode_on_a_later_day_is_told_under_its_own_key(self) -> None:
        first = self._passes([16, 30], at=self.DAY_ONE)
        second = self._passes([16] * 3, at=self.DAY_TWO)

        keys = [call.kwargs["idempotency_key"] for call in (*first.call_args_list, *second.call_args_list)]
        assert keys == [
            f"resource-reclaim-blocked:{self.DAY_ONE.isoformat()}",
            f"resource-reclaim-blocked:{self.DAY_TWO.isoformat()}",
        ]

    def test_through_the_real_egress_pressure_that_persists_past_midnight_is_told_once(self) -> None:
        reading = ResourceReading(disk_free_gb=16, ram_avail_gb=None)
        with patch(f"{_SWEEP}.measure_resources", return_value=reading):
            for at in (self.DAY_ONE, self.DAY_TWO):
                with patch("django.utils.timezone.now", return_value=at):
                    self._sweep()

        assert BotPing.objects.filter(idempotency_key__startswith="resource-reclaim-blocked:").count() == 1

    def test_a_volume_out_of_inodes_stays_blocked_and_is_told_whatever_its_free_bytes(self) -> None:
        reading = ResourceReading(disk_free_gb=200.0, ram_avail_gb=None, disk_inodes_free_percent=0.0)
        payload = {"free_gb": 200.0, "inodes_free_percent": 0.0}
        with (
            patch(f"{_SWEEP}.notify_user_outcome", return_value=DELIVERED) as sent,
            patch(f"{_SWEEP}.measure_resources", return_value=reading),
        ):
            from teatree.loop.mechanical_artifacts import sweep_artifacts

            sweep_artifacts(payload)

        assert ResourcePressureMarker.load().reclaim_blocked_since is not None
        assert "0.0% of its inodes free" in sent.call_args.args[0]

    def test_the_notice_informs_in_plain_words_and_asks_nothing(self) -> None:
        sent = self._passes([16])

        text = sent.call_args.args[0]
        assert sent.call_args.kwargs["kind"] == NotifyKind.INFO
        assert sent.call_args.kwargs["audience"] == NotifyAudience.ADMIN_ESCALATION
        assert "16.0 GB free" in text
        assert "17.0 GB" in text
        assert "reclaimed" in text
        assert not any(leak in text for leak in ("4242", "REFUSED", "SKIP", "?"))

    def test_the_notice_names_the_largest_consumers_first(self) -> None:
        with (
            patch(f"{_CONSUMERS}._docker_build_cache_bytes", return_value=3 * GIB),
            patch(f"{_CONSUMERS}._worktree_bytes", return_value=40 * GIB),
        ):
            sent = self._passes([16])

        assert "worktrees/env dirs 40.0 GiB; Docker build cache 3.0 GiB" in sent.call_args.args[0]

    def test_through_the_real_egress_the_flapping_box_is_recorded_once_and_never_as_a_question(self) -> None:
        with patch(f"{_SWEEP}.measure_resources") as measure:
            for free_gb in (16, 30, 16, 30, 16, 30, 16):
                measure.return_value = ResourceReading(disk_free_gb=free_gb, ram_avail_gb=None)
                self._sweep()

        rows = BotPing.objects.filter(idempotency_key__startswith="resource-reclaim-blocked:")
        assert [(row.kind, row.audience) for row in rows] == [("info", "owner_escalation")]

    def test_recovery_ends_the_episode_but_keeps_the_days_notice_budget(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.reclaim_blocked_since = timezone.now()
        marker.last_reclaim_notice_at = timezone.now()
        marker.save(update_fields=["reclaim_blocked_since", "last_reclaim_notice_at"])

        self._passes([30])

        marker.refresh_from_db()
        assert marker.reclaim_blocked_since is None
        assert marker.last_reclaim_notice_at is not None


class AllRefusedPassTests(_SweepFixture):
    """A pass that freed nothing because every step needing the process table refused is no healthy tick."""

    def setUp(self) -> None:
        super().setUp()
        blind = ProcessTable(frozenset(), "", ("pod peer-a has published no table",))
        unsighted = ScratchSweepPlan(
            root="/ws", retention_days=3.0, entries=(), probe_gap="process table unusable: peer-a", refused=True
        )
        self.enterContext(patch.dict(os.environ, {"FACTORY_ROLE": "worker"}))
        self.enterContext(patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=unsighted))
        self.process_table = self.enterContext(patch(f"{_SWEEP}.read_process_table", return_value=blind))
        self.enterContext(patch(f"{_SWEEP}.reap_orphan_raw_worktrees", return_value=[]))
        self.idle_databases = self.enterContext(
            patch(f"{_SWEEP}.reap_idle_isolated_databases", return_value=[_IDLE_DATABASES_REFUSED])
        )
        self.enterContext(patch(f"{_SWEEP}.sweep_run_scratch", return_value=RunScratchSweepResult()))
        self.temp_scratch = self.enterContext(
            patch(
                f"{_SWEEP}.sweep_scratch", return_value=ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=())
            )
        )

    def _rows(self) -> list[KnownIssue]:
        return list(KnownIssue.objects.filter(kind=ReportKind.RECLAIM_ALL_REFUSED))

    def test_a_pass_every_step_refused_writes_one_health_row_however_often_it_repeats(self) -> None:
        self._sweep()
        self._sweep()

        (row,) = self._rows()
        assert "nothing freed, all steps refused" in row.summary
        assert "control" in row.summary
        assert row.resolved_at is None

    def test_a_pass_that_frees_bytes_writes_none_and_closes_the_row_the_refusals_wrote(self) -> None:
        self._sweep()
        freed = ScratchSweepPlan(root="/tmp", retention_days=1 / 6, entries=(), applied=True, reclaimed_bytes=GIB)
        self.temp_scratch.return_value = freed

        self._sweep()

        (row,) = self._rows()
        assert row.resolved_at is not None

    def test_a_pass_where_one_step_ran_and_found_nothing_is_not_all_refused(self) -> None:
        ran = ScratchSweepPlan(root="/ws", retention_days=3.0, entries=(), applied=True)

        with patch(f"{_SWEEP}.sweep_workspace_scratch", return_value=ran):
            self._sweep()

        assert self._rows() == []

    def test_a_pass_where_idle_database_copies_were_checked_and_kept_is_not_all_refused(self) -> None:
        self.idle_databases.return_value = [
            "KEPT idle database '/env/a': no registered checkout can prove its ticket is idle"
        ]

        self._sweep()

        assert self._rows() == []

    def test_a_pass_that_deleted_idle_database_copies_before_it_refused_is_not_all_refused(self) -> None:
        self.idle_databases.return_value = ["RECLAIMED idle database '/env/a/db.sqlite3'", _IDLE_DATABASES_REFUSED]

        self._sweep()

        assert self._rows() == []

    def test_a_pass_where_the_unregistered_checkout_reap_ran_is_not_all_refused(self) -> None:
        self.process_table.return_value = ProcessTable(frozenset(), "/proc")

        self._sweep()

        assert self._rows() == []
