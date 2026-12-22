"""Dormant-artifact eviction — the lossless reclaim, and the guards that keep it lossless.

Real ``git`` checkouts under ``tmp_path``, because the population comes from the
filesystem scan and a mocked one would prove nothing about whether an untracked
ad-hoc checkout is covered.

Two load-bearing cases must NOT reclaim. An artifact is not written to while it is
being used, so an in-use one reads as idle by mtime — every keep-case here is
therefore driven through the process table, and the pass is refused outright when
that table cannot answer. And an overlay-provisioned artifact is a SYMLINK at the
main clone's, which every primitive this module uses reads straight through.
"""

import dataclasses
import os
import tempfile
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.cleanup import artifact_eviction, artifact_removal, artifact_sizing, process_table
from teatree.core.cleanup.artifact_eviction import (
    _ARTIFACT_NAMES,
    ArtifactCandidate,
    ArtifactEvictionPlan,
    EvictionOutcome,
    evict_artifacts,
    plan_artifact_eviction,
)
from teatree.core.cleanup.artifact_lock import artifact_source_lock
from teatree.core.cleanup.artifact_removal import EVICTED_PREFIX
from teatree.core.cleanup.artifact_sizing import MAX_EVICTIONS_PER_PASS
from teatree.core.cleanup.checkout_registry import _NEVER_A_CHECKOUT, CheckoutRegistry
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.cleanup.reclaim_pressure import effective_idle_days
from teatree.core.models import Session, Task, Ticket, TicketTransition, Worktree
from tests._allocated_space import allocated_space
from tests._git_repo import make_git_repo, plant_review_evidence_receipt, run_git
from tests._hook_env import HOOK_ENV_NAME
from tests._process_table_venue import (
    answering_peer,
    blinded_process_table,
    child_working_in,
    holding,
    pod_venue,
    this_process_in,
    usable_process_table,
)

_REGISTRY = "teatree.core.cleanup.checkout_registry"
_POPULATION = "teatree.core.cleanup.venue_population"
_LONG_AGO = 1_600_000_000  # comfortably beyond any idle threshold under test

# Spelled out rather than read from the module: a coverage test driven by the very
# constant it is meant to pin passes at any width, including the two-name one.
_EVICTABLE = (
    ".venv",
    ".venv-hook*",
    "node_modules",
    ".nx",
    ".angular",
    "mutants",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
)
_TOOL_CACHES = ("__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache")

#: One directory name per entry above. The hook environment is platform-scoped, so no
#: checkout ever holds the pattern's own spelling and a planting test cannot use it.
_EVICTABLE_ON_DISK = (".venv", HOOK_ENV_NAME, "node_modules", ".nx", ".angular")


def _age(*paths: Path) -> None:
    for path in paths:
        os.utime(path, (_LONG_AGO, _LONG_AGO))


#: What each name's documented rebuild command looks for. Planted by default, because
#: every case except the rebuildability ones is about a NORMAL checkout — one where the
#: artifact really is restorable — and omitting it would make them pass for the wrong
#: reason.
_REBUILD_INPUT = {".venv": "pyproject.toml", ".venv-hook*": "pyproject.toml", "node_modules": "package-lock.json"}

# The shipped thresholds, so the escalation tests exercise the real decay.
_WARN_GB = 25.0
_CRIT_GB = 10.0
_IDLE_DAYS = 2.0


def _criterion(free_gb: float) -> float | None:
    return effective_idle_days(free_gb=free_gb, warn_gb=_WARN_GB, crit_gb=_CRIT_GB, idle_days=_IDLE_DAYS)


def _touched_an_hour_ago(checkout: Path, artifact: Path) -> None:
    """What a directory some other process rebuilds every few hours looks like."""
    stamp = timezone.now().timestamp() - 3600
    os.utime(artifact, (stamp, stamp))
    os.utime(checkout, (stamp, stamp))


def _manifest_for(name: str) -> str | None:
    """Matched here rather than through the module under test, which owns the same question."""
    return next((manifest for pattern, manifest in _REBUILD_INPUT.items() if fnmatchcase(name, pattern)), None)


def _artifact_in(
    checkout: Path,
    *,
    name: str = ".venv",
    dormant: bool = True,
    size: int = 4096,
    rebuildable: bool = True,
) -> Path:
    artifact = checkout / name
    (artifact / "lib").mkdir(parents=True)
    (artifact / "lib" / "big.so").write_bytes(b"x" * size)
    if rebuildable and (manifest := _manifest_for(name)):
        (checkout / manifest).touch()
    if dormant:
        _age(artifact, checkout)
    return artifact


class _EvictionFixture(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self.workspace = tmp_path
        self.host_proc = tmp_path / "host-proc"
        self.host_proc.mkdir()
        self.enterContext(patch.object(process_table, "_HOST_PROC_ROOT", self.host_proc))
        self.enterContext(patch(f"{_POPULATION}.venue_checkout_roots", return_value=(tmp_path,)))
        self.enterContext(patch(f"{_REGISTRY}.Path.cwd", return_value=tmp_path / "nowhere"))
        self.this_process = this_process_in(self.host_proc)

    def _process_working_in(self, directory: Path, *, pid: str = "4242") -> None:
        (self.host_proc / pid).mkdir(parents=True)
        (self.host_proc / pid / "cwd").symlink_to(directory)
        (self.host_proc / pid / "exe").symlink_to(directory / "bin" / "process")

    def _some_process_exists(self) -> None:
        """A readable table with a process placed nowhere near any checkout."""
        self._process_working_in(self.workspace / "unrelated", pid="1")

    def _plan(self, *, idle_days: float | None = 1) -> ArtifactEvictionPlan:
        return plan_artifact_eviction(self.workspace, idle_days=idle_days)


class TestPressureEscalation(_EvictionFixture):
    """Age stops gating as the disk fills; liveness never does."""

    def test_a_claimed_task_keeps_an_idle_venv(self) -> None:
        checkout = make_git_repo(self.workspace / "busy-ticket")
        artifact = _artifact_in(checkout)
        self._some_process_exists()
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/5615")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="org/repo",
            branch="busy",
            extra={"worktree_path": str(checkout)},
        )
        session = Session.objects.create(ticket=ticket, overlay="test")
        session.ended_at = timezone.now()
        session.save(update_fields=["ended_at"])
        Task.objects.create(ticket=ticket, session=session, status=Task.Status.CLAIMED)

        plan = self._plan(idle_days=None)

        assert artifact not in {candidate.artifact for candidate in plan.candidates}
        assert any("active/claimed task" in reason for reason in plan.kept)

    def test_a_recent_write_inside_a_ticket_venv_keeps_it_under_pressure(self) -> None:
        checkout = make_git_repo(self.workspace / "recent-ticket")
        artifact = _artifact_in(checkout)
        (artifact / "lib" / "big.so").write_bytes(b"new")
        self._some_process_exists()
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/5616")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="org/repo",
            branch="recent",
            extra={"worktree_path": str(checkout)},
        )

        plan = self._plan(idle_days=None)

        assert artifact not in {candidate.artifact for candidate in plan.candidates}
        assert any("written in the last 2 hours" in reason for reason in plan.kept)

    def test_an_idle_ticket_venv_is_still_removed(self) -> None:
        checkout = make_git_repo(self.workspace / "idle-ticket")
        artifact = _artifact_in(checkout)
        _age(artifact / "lib" / "big.so", artifact / "lib", artifact, checkout)
        self._some_process_exists()
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/5617")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="org/repo",
            branch="idle",
            extra={"worktree_path": str(checkout)},
        )

        plan = self._plan(idle_days=None)
        outcome = evict_artifacts(plan)

        assert not artifact.exists()
        assert outcome.freed_bytes > 0

    def _idle_registered_venv(self, name: str, *, last_activity_hours_ago: float) -> Path:
        checkout = make_git_repo(self.workspace / name)
        artifact = _artifact_in(checkout)
        _age(artifact / "lib" / "big.so", artifact / "lib", artifact, checkout)
        self._some_process_exists()
        ticket = Ticket.objects.create(overlay="test", issue_url=f"https://example.com/issues/{name}")
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="org/repo", branch=name, extra={"worktree_path": str(checkout)}
        )
        edge = TicketTransition.objects.create(ticket=ticket, from_state="scoped", to_state="work_started")
        stamp = timezone.now() - timedelta(hours=last_activity_hours_ago)
        TicketTransition.objects.filter(pk=edge.pk).update(created_at=stamp)
        return artifact

    def test_a_ticket_active_within_two_hours_keeps_its_idle_venv(self) -> None:
        artifact = self._idle_registered_venv("active-hour-ago", last_activity_hours_ago=1.9)

        plan = self._plan(idle_days=None)
        evict_artifacts(plan)

        assert artifact.exists()
        assert any("ticket was active in the last 2 hours" in reason for reason in plan.kept)

    def test_a_ticket_quiet_for_over_two_hours_no_longer_keeps_its_idle_venv(self) -> None:
        artifact = self._idle_registered_venv("quiet-three-hours", last_activity_hours_ago=2.1)

        evict_artifacts(self._plan(idle_days=None))

        assert not artifact.exists()

    def test_a_reaper_pinned_checkout_keeps_its_idle_venv(self) -> None:
        checkout = make_git_repo(self.workspace / "pinned-ticket")
        artifact = _artifact_in(checkout)
        _age(artifact / "lib" / "big.so", artifact / "lib", artifact, checkout)
        self._some_process_exists()
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/5618")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="org/repo",
            branch="pinned",
            extra={"worktree_path": str(checkout), "reaper_pinned": True},
        )

        plan = self._plan(idle_days=None)
        outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert outcome.freed_bytes == 0
        assert any("reaper_pinned" in reason for reason in plan.kept)

    def test_a_finished_tickets_checkout_loses_its_build_products_without_waiting_out_the_window(self) -> None:
        self._some_process_exists()
        for state, evicted in ((Ticket.State.MERGED, True), (Ticket.State.WORK_STARTED, False)):
            with self.subTest(state=state):
                checkout = make_git_repo(self.workspace / f"ticket-{state}")
                modules = _artifact_in(checkout, name="node_modules")
                venv = _artifact_in(checkout)
                _age(venv / "lib" / "big.so", venv / "lib")
                _touched_an_hour_ago(checkout, modules)
                ticket = Ticket.objects.create(overlay="test", issue_url=f"https://example.com/issues/{state}")
                ticket.state = state
                ticket.save(update_fields=["state"])
                Worktree.objects.create(
                    ticket=ticket,
                    overlay="test",
                    repo_path="org/repo",
                    branch=state,
                    extra={"worktree_path": str(checkout)},
                )

                evict_artifacts(self._plan(idle_days=_IDLE_DAYS))

                assert modules.exists() is not evicted
                assert venv.exists() is not evicted
                assert (checkout / ".git").exists()

    def _open_ticket_checkout(self, name: str) -> tuple[Path, Ticket]:
        checkout = make_git_repo(self.workspace / name)
        (checkout / "app.py").write_text("print('work')\n")
        run_git(checkout, "add", "app.py")
        run_git(checkout, "commit", "-qm", "work")
        ticket = Ticket.objects.create(overlay="test", issue_url=f"https://example.com/issues/{name}")
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="org/repo", branch=name, extra={"worktree_path": str(checkout)}
        )
        return checkout, ticket

    def test_an_idle_open_tickets_checkout_loses_its_build_products_and_keeps_its_work(self) -> None:
        self._some_process_exists()
        checkout, _ticket = self._open_ticket_checkout("idle-open")
        modules, venv = _artifact_in(checkout, name="node_modules"), _artifact_in(checkout)
        _age(venv / "lib" / "big.so", venv / "lib", checkout)

        evict_artifacts(self._plan(idle_days=_IDLE_DAYS))

        assert not modules.exists()
        assert not venv.exists()
        assert (checkout / "app.py").read_text() == "print('work')\n"
        assert run_git(checkout, "log", "-1", "--format=%s").strip() == "work"

    def test_a_running_task_or_a_recent_touch_keeps_every_build_product(self) -> None:
        self._some_process_exists()
        busy, ticket = self._open_ticket_checkout("busy-open")
        busy_modules = _artifact_in(busy, name="node_modules")
        session = Session.objects.create(ticket=ticket, overlay="test")
        Task.objects.create(ticket=ticket, session=session, status=Task.Status.CLAIMED)
        recent, _ = self._open_ticket_checkout("recent-open")
        recent_modules = _artifact_in(recent, name="node_modules")
        _touched_an_hour_ago(recent, recent_modules)

        plan = self._plan(idle_days=_IDLE_DAYS)
        evict_artifacts(plan)

        assert busy_modules.exists()
        assert recent_modules.exists()
        assert any(str(busy_modules) in reason and "claimed task" in reason for reason in plan.kept), plan.kept

    def test_under_pressure_the_oldest_checkout_goes_first(self) -> None:
        self._some_process_exists()
        older = _artifact_in(make_git_repo(self.workspace / "b-older"), name="node_modules", size=16)
        newer = _artifact_in(make_git_repo(self.workspace / "a-newer"), name="node_modules", size=1 << 20)
        stamp = timezone.now().timestamp() - 3600
        os.utime(newer, (stamp, stamp))
        os.utime(newer.parent, (stamp, stamp))

        with patch.object(artifact_sizing, "MAX_EVICTIONS_PER_PASS", 1):
            evict_artifacts(self._plan(idle_days=None))

        assert not older.exists()
        assert newer.exists(), "the bigger but younger one waits for the next pass"

    def test_a_fresh_artifact_is_evicted_below_the_critical_floor(self) -> None:
        checkout = make_git_repo(self.workspace / "fresh")
        artifact = _artifact_in(checkout, dormant=False)
        self._some_process_exists()

        plan = self._plan(idle_days=_criterion(0.2))
        outcome = evict_artifacts(plan)

        assert not artifact.exists(), "below the floor a rebuildable cache is not worth an age test"
        assert outcome.freed_bytes > 0
        assert (checkout / ".git").exists(), "the checkout holds the work; only the cache goes"

    def test_liveness_keeps_a_held_artifact_at_critical_while_its_free_sibling_goes(self) -> None:
        held = make_git_repo(self.workspace / "held")
        free = make_git_repo(self.workspace / "free")
        _artifact_in(held, dormant=False)
        _artifact_in(free, dormant=False)
        self._process_working_in(held / "src")

        plan = self._plan(idle_days=_criterion(0.2))
        evict_artifacts(plan)

        assert (held / ".venv").exists(), "liveness is the sole guard once age stops gating"
        assert not (free / ".venv").exists(), "and that guard is only meaningful if the pass reaches it"
        assert any("a live process is working inside the checkout" in line for line in plan.kept)

    def test_liveness_refuses_at_every_pressure_level(self) -> None:
        held = make_git_repo(self.workspace / "held")
        artifact = _artifact_in(held, dormant=False)
        self._process_working_in(held / "src")

        for free_gb in (0.2, 17.5, 200.0):
            with self.subTest(free_gb=free_gb):
                evict_artifacts(self._plan(idle_days=_criterion(free_gb)))
                assert artifact.exists()

    def test_an_unrebuildable_artifact_survives_below_the_floor(self) -> None:
        """Pressure relaxes AGE. It must not relax the proof that the delete is recoverable."""
        checkout = make_git_repo(self.workspace / "scratch")
        artifact = _artifact_in(checkout, name="node_modules", dormant=False, rebuildable=False)
        self._some_process_exists()

        plan = self._plan(idle_days=_criterion(0.2))
        evict_artifacts(plan)

        assert artifact.exists()

    def test_an_hourly_rewritten_checkout_does_not_become_permanently_ineligible(self) -> None:
        """Churn faster than the artifact idle window used to confer immunity on every pass, forever."""
        churned = make_git_repo(self.workspace / "churned")
        artifact = _artifact_in(churned, dormant=False)
        _touched_an_hour_ago(churned, artifact)
        self._some_process_exists()

        plan = self._plan(idle_days=_criterion(0.2))
        evict_artifacts(plan)

        assert not artifact.exists()
        assert not any("too recently" in line for line in plan.kept)


class TestEvidenceCheckouts(_EvictionFixture):
    """A checkout holding a review-evidence receipt, or marked evidence/rescue/backup, keeps its artifacts."""

    def _idle_checkout(self, checkout: Path) -> Path:
        artifact = _artifact_in(checkout)
        _age(artifact / "lib" / "big.so", artifact / "lib", artifact, checkout)
        self._some_process_exists()
        return artifact

    def _register(self, checkout: Path, *, branch: str) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url=f"https://example.com/issues/{branch}")
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="org/repo", branch=branch, extra={"worktree_path": str(checkout)}
        )

    def test_a_receipt_keeps_an_idle_venv_that_has_no_ticket_row(self) -> None:
        checkout = make_git_repo(self.workspace / "unregistered")
        artifact = self._idle_checkout(checkout)
        plant_review_evidence_receipt(checkout)

        plan = self._plan(idle_days=None)
        outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert outcome.freed_bytes == 0
        assert any("review-evidence receipt" in reason for reason in plan.kept)

    def test_a_receipt_keeps_an_idle_venv_whose_ticket_row_has_an_ordinary_branch(self) -> None:
        checkout = make_git_repo(self.workspace / "registered")
        artifact = self._idle_checkout(checkout)
        self._register(checkout, branch="feature-ordinary")
        plant_review_evidence_receipt(checkout)

        plan = self._plan(idle_days=None)
        evict_artifacts(plan)

        assert artifact.exists()
        assert any("review-evidence receipt" in reason for reason in plan.kept)

    def test_a_receipt_git_keeps_outside_a_linked_worktree_still_keeps_its_venv(self) -> None:
        main = make_git_repo(self.workspace / "main-clone")
        linked = self.workspace / "linked"
        run_git(main, "worktree", "add", "-q", "-b", "feature-linked", str(linked))
        artifact = self._idle_checkout(linked)
        receipt = plant_review_evidence_receipt(linked)

        plan = self._plan(idle_days=None)
        evict_artifacts(plan)

        assert linked not in receipt.parents
        assert artifact.exists()

    def test_a_receipt_keeps_every_artifact_name_not_only_the_venv(self) -> None:
        checkout = make_git_repo(self.workspace / "node-evidence")
        artifact = _artifact_in(checkout, name="node_modules")
        self._some_process_exists()
        plant_review_evidence_receipt(checkout)

        evict_artifacts(self._plan(idle_days=None))

        assert artifact.exists()

    def test_a_receipt_written_after_planning_stops_the_deletion(self) -> None:
        checkout = make_git_repo(self.workspace / "reviewed-mid-batch")
        artifact = self._idle_checkout(checkout)
        plan = self._plan(idle_days=None)
        plant_review_evidence_receipt(checkout)

        outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert any("review-evidence receipt" in skipped for skipped in outcome.skipped)

    def test_an_evidence_branch_keeps_the_venv_without_any_receipt_or_ticket_row(self) -> None:
        checkout = make_git_repo(self.workspace / "rescue-branch")
        run_git(checkout, "checkout", "-q", "-b", "rescue/old-work")
        artifact = self._idle_checkout(checkout)

        plan = self._plan(idle_days=None)
        evict_artifacts(plan)

        assert artifact.exists()
        assert any("rescue/old-work" in reason for reason in plan.kept)

    def test_an_idle_checkout_with_no_receipt_and_an_ordinary_branch_is_still_evicted(self) -> None:
        checkout = make_git_repo(self.workspace / "ordinary")
        artifact = self._idle_checkout(checkout)

        outcome = evict_artifacts(self._plan(idle_days=None))

        assert not artifact.exists()
        assert outcome.freed_bytes > 0


class TestEviction(_EvictionFixture):
    def test_a_dormant_venv_is_evicted_and_its_checkout_survives(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        venv = _artifact_in(checkout)
        self._some_process_exists()

        plan = self._plan()
        outcome = evict_artifacts(plan)

        assert not venv.exists()
        assert (checkout / ".git").exists(), "the checkout holds the work; only the cache goes"
        assert outcome.freed_bytes > 0
        assert plan.considered == 1

    def test_an_untracked_checkout_is_covered(self) -> None:
        """No ``Worktree`` row exists — a ledger-keyed reaper walks straight past these."""
        adhoc = make_git_repo(self.workspace / "wt-adhoc")
        venv = _artifact_in(adhoc)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not venv.exists()

    def test_every_rebuildable_artifact_name_is_covered(self) -> None:
        """The widening: venvs were never the whole 165.7 GB — node_modules dwarfs them."""
        checkout = make_git_repo(self.workspace / "clone")
        artifacts = [_artifact_in(checkout, name=name) for name in _EVICTABLE_ON_DISK]
        _age(checkout)
        self._some_process_exists()

        plan = self._plan()
        evict_artifacts(plan)

        assert plan.considered == len(_EVICTABLE_ON_DISK)
        assert [a for a in artifacts if a.exists()] == []

    def test_every_platforms_hook_environment_is_covered(self) -> None:
        """A bind-mounted clone holds one hook environment per platform, plus rebuild husks.

        The name is platform-scoped, so a fixed-name reaper walks past all but its own and
        the ~650 MB each carries.
        """
        checkout = make_git_repo(self.workspace / "clone")
        foreign = _artifact_in(checkout, name=".venv-hook-linux-aarch64")
        husk = _artifact_in(checkout, name=".venv-hook.broken-darwin-1787810455")
        _age(checkout)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not foreign.exists()
        assert not husk.exists()


class TestPodVenue(_EvictionFixture):
    def test_a_pod_keeps_a_peer_held_artifact_and_reclaims_the_idle_neighbour(self) -> None:
        held = make_git_repo(self.workspace / "held")
        idle = make_git_repo(self.workspace / "idle")
        held_artifact = _artifact_in(held)
        idle_artifact = _artifact_in(idle)
        worker_proc = usable_process_table(self.workspace / "worker-proc", working_in=self.workspace / "unrelated")
        peer_table = ProcessTable(frozenset({held.resolve()}), "/proc")

        with (
            pod_venue(venue=worker_proc, marker=self.workspace / ".dockerenv", roster=lambda: ("peer-a",)),
            answering_peer("peer-a", peer_table),
        ):
            plan = self._plan()
            outcome = evict_artifacts(plan)

        assert plan.refusal == ""
        assert (held_artifact / "lib" / "big.so").stat().st_size == 4096
        assert not idle_artifact.exists()
        assert (idle / ".git").exists()
        assert outcome.freed_bytes > 0

    def test_a_pod_keeps_the_checkout_a_live_child_works_in_and_evicts_its_idle_neighbour(self) -> None:
        held = make_git_repo(self.workspace / "held")
        idle = make_git_repo(self.workspace / "idle")
        held_artifact = _artifact_in(held)
        idle_artifact = _artifact_in(idle)

        with (
            pod_venue(venue=Path("/proc"), marker=self.workspace / ".dockerenv"),
            child_working_in(held),
        ):
            plan = self._plan()
            outcome = evict_artifacts(plan)

        assert plan.refusal == ""
        assert held_artifact.exists()
        assert not idle_artifact.exists()
        assert outcome.freed_bytes > 0
        assert any("live process" in kept and str(held_artifact) in kept for kept in plan.kept)


class TestSymlinkSafety(_EvictionFixture):
    """A provisioned artifact is a LINK at the main clone's, and every primitive follows it.

    Measured: ``is_dir()`` returns True on the link (so it is selected), ``os.walk``
    descends a symlinked top (so it is sized as the clone), and only ``rmtree``'s own
    ``OSError`` — swallowed until now — kept the shared tree alive.
    """

    def _clone_with_worktree_links(self) -> tuple[Path, dict[str, dict[str, Path]]]:
        """A main clone with a live agent in it, and a worktree whose artifacts link at its.

        The clone's own artifacts are DORMANT — the liveness guard is what keeps them,
        exactly as on the real box. Ageing them is what makes the links dormant too
        (``stat`` follows the link), so the symlink guard is the only thing left
        deciding, rather than the idle window standing in for it.
        """
        clone = make_git_repo(self.workspace / "clone")
        shared = {name: _artifact_in(clone, name=name, size=100_000) for name in (".venv", "node_modules")}
        self._process_working_in(clone / "src")
        worktree = make_git_repo(self.workspace / "wt-1234")
        links = {name: worktree / name for name in shared}
        for name, link in links.items():
            link.symlink_to(shared[name])
        _age(worktree)
        return clone, {"shared": shared, "links": links}

    def test_the_symlink_target_survives_and_the_link_is_never_touched(self) -> None:
        clone, paths = self._clone_with_worktree_links()
        shared, links = paths["shared"], paths["links"]

        plan = self._plan()
        evict_artifacts(plan)

        for name, target in shared.items():
            assert (target / "lib" / "big.so").read_bytes() == b"x" * 100_000, f"{name} in {clone} lost its bytes"
        for name, link in links.items():
            assert link.is_symlink(), f"the {name} link is a provisioned artifact the overlay health-checks"
        planned = {candidate.artifact for candidate in plan.candidates}
        assert planned.isdisjoint(links.values()), "a symlinked artifact is not a candidate at all"
        for link in links.values():
            assert any(str(link) in kept and "symlink" in kept for kept in plan.kept), plan.kept

    def test_a_symlinked_artifact_is_never_sized_through_the_link(self) -> None:
        """``os.walk`` descends a symlinked TOP, so sizing one reports the clone's bytes.

        Under size-ordered selection that promotes exactly the candidates that free
        nothing to the front of the queue.
        """
        self._clone_with_worktree_links()

        plan = self._plan()

        assert plan.estimated_bytes == 0, "the only artifacts in the pool are links; nothing is reclaimable"

    def test_an_artifact_that_became_a_symlink_after_planning_is_not_deleted(self) -> None:
        """Provisioning replaces a real dir with a link mid-window — that is what the overlay step does."""
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules", dormant=False, size=100_000)
        worktree = make_git_repo(self.workspace / "wt-1234")
        artifact = _artifact_in(worktree, name="node_modules")
        self._some_process_exists()

        plan = self._plan()
        assert [candidate.artifact for candidate in plan.candidates] == [artifact], "the control: it was planned"
        artifact.rename(worktree / "node_modules.gone")
        artifact.symlink_to(shared)
        outcome = evict_artifacts(plan)

        assert (shared / "lib" / "big.so").exists(), "the clone's tree must survive the mid-window swap"
        assert artifact.is_symlink()
        assert outcome.freed_bytes == 0
        assert any("became a symlink" in line for line in outcome.skipped), outcome.skipped

    def test_a_refused_delete_is_reported_never_swallowed(self) -> None:
        """A refused ``rmtree`` read exactly like a successful one — no line, no reason."""
        checkout = make_git_repo(self.workspace / "clone")
        venv = _artifact_in(checkout)
        self._some_process_exists()

        plan = self._plan()
        assert plan.candidates, "the control: it was planned for eviction"
        refusal = OSError("Cannot move a symbolic link aside")
        with patch.object(artifact_removal.os, "rename", side_effect=refusal):
            outcome = evict_artifacts(plan)

        assert venv.exists()
        assert outcome.freed_bytes == 0, "a delete that did not happen freed nothing"
        assert any("symbolic link" in line for line in outcome.skipped), outcome.skipped

    def test_sizing_never_credits_a_link_out_of_the_tree(self) -> None:
        """A ``node_modules`` is full of internal links; their targets are not its bytes."""
        checkout = make_git_repo(self.workspace / "clone")
        outside = self.workspace / "outside.bin"
        outside.write_bytes(b"y" * 500_000)
        artifact = _artifact_in(checkout, name="node_modules", size=4096)
        (artifact / ".bin").mkdir()
        (artifact / ".bin" / "linked").symlink_to(outside)
        _age(artifact, checkout)
        self._some_process_exists()

        plan = self._plan()

        assert plan.estimated_bytes == allocated_space(artifact / "lib/big.so")

    def test_artifact_estimate_and_yield_use_allocated_bytes(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, size=1_024)
        allocated_bytes = allocated_space(artifact / "lib/big.so")
        sparse = artifact / "lib/sparse"
        with sparse.open("wb") as stream:
            stream.truncate(1 << 29)
        assert sparse.stat().st_blocks == 0
        _age(artifact, checkout)
        self._some_process_exists()

        plan = self._plan()
        outcome = evict_artifacts(plan)

        assert not artifact.exists()
        assert plan.estimated_bytes == outcome.freed_bytes == allocated_bytes > 0


class TestSharedSymlinkTargetSafety(_EvictionFixture):
    """The link is guarded; the shared TARGET needs its own guard.

    An overlay points EVERY worktree's ``node_modules``/``.venv`` at ONE real directory
    in the main clone. That target is a real directory at a checkout root, so
    the candidate scan selects it and no guard knows other checkouts depend on it:
    ``_in_use_reason`` asks about the sweeping process and the clone's own process
    placement (a node process runs with its cwd in the WORKTREE and its exe under
    ``~/.nvm``, so neither lands in the clone), and ``_dormancy_reason`` reads only the
    clone's own mtimes. Being the largest object on the box, size-ordered selection
    promotes it FIRST.

    ``TestSymlinkSafety._clone_with_worktree_links`` cannot exercise this: it keeps the
    clone's artifacts alive by planting a process inside the clone, so liveness decides
    before the target guard is ever reached.
    """

    def _dormant_clone_target_and_link(self) -> tuple[Path, Path]:
        """A shared target with NO live process anywhere near it and mtimes past the window."""
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules", size=200_000)
        worktree = make_git_repo(self.workspace / "wt-1234")
        link = worktree / "node_modules"
        link.symlink_to(shared)
        _age(clone, worktree, shared)
        self._some_process_exists()
        return shared, link

    def test_a_dormant_shared_target_is_not_a_candidate(self) -> None:
        shared, _link = self._dormant_clone_target_and_link()

        plan = self._plan()
        evict_artifacts(plan)

        assert (shared / "lib" / "big.so").read_bytes() == b"x" * 200_000, (
            "the shared target was deleted — every worktree's link now dangles at once"
        )
        assert shared not in {candidate.artifact for candidate in plan.candidates}
        assert any(str(shared) in kept for kept in plan.kept), plan.kept

    def test_the_keep_reason_names_the_dependency_not_idleness(self) -> None:
        """A reason that says "dormant" would invite raising the idle window to reclaim it."""
        shared, _link = self._dormant_clone_target_and_link()

        kept = [line for line in self._plan().kept if str(shared) in line]

        assert kept, "the target must be REPORTED, not silently absent"
        assert "symlink" in kept[0], kept
        assert "checkout" in kept[0], kept

    def test_the_guard_survives_a_link_planted_after_planning(self) -> None:
        """The real provisioning sequence: the worktree is created first, its links land later.

        ``workspace ticket`` creates the checkout and ``worktree provision`` symlinks its
        artifacts, so a plan computed between the two sees a checkout carrying no link and
        would delete the clone tree the next step is about to point at. Re-resolving the
        set at deletion is what catches it — the same reason liveness is re-established
        there rather than inherited from a snapshot taken before minutes of walks.
        """
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules", size=100_000)
        worktree = make_git_repo(self.workspace / "wt-5678")
        self._some_process_exists()

        plan = self._plan()
        assert [candidate.artifact for candidate in plan.candidates] == [shared], "the control: it was planned"
        (worktree / "node_modules").symlink_to(shared)
        outcome = evict_artifacts(plan)

        assert (shared / "lib" / "big.so").exists(), "a link planted mid-window must still be honoured"
        assert outcome.freed_bytes == 0
        assert any(str(shared) in line for line in outcome.skipped), outcome.skipped

    def test_an_unresolvable_link_makes_the_population_incomplete_rather_than_targetless(self) -> None:
        """Failing OPEN here leaves the real target unprotected — the wrong way for this guard.

        The refusal is scoped to the one link: ``resolve`` is the checkout scan's primitive
        too, so blanket-patching it empties the population and the case never arises.
        """
        shared, link = self._dormant_clone_target_and_link()
        real_resolve = Path.resolve
        eloop = OSError("ELOOP")

        def _refuse_that_one_link(path: Path, *, strict: bool = False) -> Path:
            if path == link:
                raise eloop
            return real_resolve(path, strict=strict)

        with patch.object(Path, "resolve", _refuse_that_one_link):
            plan = self._plan()
            evict_artifacts(plan)

        assert any(str(link) in gap for gap in plan.gaps), plan.gaps
        assert shared.exists(), "a link nobody could resolve is not a link pointing nowhere"

    def test_a_plan_carrying_candidates_but_no_population_is_refused(self) -> None:
        """An empty population makes the shared-target guard vacuous — indistinguishable from safe."""
        candidate = ArtifactCandidate(self.workspace / "clone" / "node_modules", self.workspace / "clone", 1)

        outcome = evict_artifacts(ArtifactEvictionPlan(candidates=(candidate,)))

        assert outcome.refusal
        assert outcome.freed_bytes == 0

    def test_a_target_nobody_links_at_is_still_evicted(self) -> None:
        """Anti-vacuity: the guard must key on the link set, not on being in a clone."""
        clone = make_git_repo(self.workspace / "clone")
        unshared = _artifact_in(clone, name="node_modules", size=200_000)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not unshared.exists(), "with no link pointing at it, the artifact is ordinary reclaim"

    def test_a_separate_git_dir_checkout_protects_its_shared_target(self) -> None:
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules", size=200_000)
        checkout = self.workspace / "standalone"
        checkout.mkdir()
        administrative = self.workspace / "standalone.git"
        run_git(checkout, "init", "-q", "-b", "main", f"--separate-git-dir={administrative}")
        run_git(checkout, "commit", "-q", "--allow-empty", "-m", "initial")
        (checkout / "node_modules").symlink_to(shared)
        _age(clone, checkout, shared)
        self._some_process_exists()

        plan = self._plan()
        outcome = evict_artifacts(plan)

        assert shared.exists()
        assert any(line.startswith(f"{shared}:") and "symlink resolves here" in line for line in plan.kept), plan.kept
        assert outcome.freed_bytes == 0


class TestNameSet(_EvictionFixture):
    def test_the_delete_set_and_the_walk_skip_set_are_deliberately_independent(self) -> None:
        """Deriving one from the other would delete repositories.

        ``_NEVER_A_CHECKOUT`` answers "can this directory CONTAIN a checkout?", which
        ``.git`` correctly cannot. The eviction set answers "is this a rebuildable
        build product?", which ``.git`` is the exact inverse of. The divergence runs
        both ways, so neither is a subset of the other.
        """
        assert _ARTIFACT_NAMES == _EVICTABLE
        assert ".git" in _NEVER_A_CHECKOUT
        assert ".git" not in _ARTIFACT_NAMES, "this set authorises deletion — .git holds every commit"
        assert HOOK_ENV_NAME not in _NEVER_A_CHECKOUT

    def test_a_root_tool_cache_goes_only_where_git_ignores_the_whole_directory(self) -> None:
        ignored = make_git_repo(self.workspace / "ignored")
        (ignored / ".gitignore").write_text("".join(f"{name}/\n" for name in _TOOL_CACHES))
        unignored = make_git_repo(self.workspace / "unignored")
        gone = [_artifact_in(ignored, name=name) for name in _TOOL_CACHES]
        kept = [_artifact_in(unignored, name=name) for name in _TOOL_CACHES]
        nested = _artifact_in(ignored / "pkg", name="__pycache__")
        _age(ignored, unignored)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert [cache for cache in gone if cache.exists()] == []
        assert all(cache.exists() for cache in kept), "an unignored directory may hold tracked source"
        assert nested.exists(), "only a checkout's root is looked at"

    def test_the_per_pass_cap_grew_with_the_name_set(self) -> None:
        assert MAX_EVICTIONS_PER_PASS == 50


class TestMutationOutput(_EvictionFixture):
    """``mutants/`` is mutmut's regenerable output, but the name is a plain word a repo may track."""

    def test_an_ignored_dormant_mutants_tree_is_evicted(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        (checkout / ".gitignore").write_text("mutants/\n")
        artifact = _artifact_in(checkout, name="mutants")
        self._some_process_exists()

        outcome = evict_artifacts(self._plan())

        assert not artifact.exists(), "an ignored mutmut tree is regenerated by the next mutation run"
        assert outcome.freed_bytes > 0
        assert (checkout / ".gitignore").exists()

    def test_a_mutants_tree_git_does_not_ignore_is_kept(self) -> None:
        checkout = make_git_repo(self.workspace / "genetics")
        artifact = _artifact_in(checkout, name="mutants")
        self._some_process_exists()

        plan = self._plan()
        evict_artifacts(plan)

        assert artifact.exists(), "an unignored mutants/ may be the repo's own source"
        assert any(str(artifact) in kept and "ignore" in kept for kept in plan.kept), plan.kept

    def test_a_force_tracked_file_under_an_ignored_mutants_tree_keeps_it(self) -> None:
        checkout = make_git_repo(self.workspace / "forced")
        (checkout / ".gitignore").write_text("mutants/\n")
        artifact = _artifact_in(checkout, name="mutants")
        run_git(checkout, "add", "-f", "mutants/lib/big.so")
        _age(artifact, checkout)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert artifact.exists(), "a tracked file inside it is work git holds, not a regenerable output"


class TestBuildOutput(_EvictionFixture):
    """A build's ``dist/`` is regenerated by the next build, but a repo may commit a folder of that name."""

    def test_an_ignored_dormant_dist_is_evicted(self) -> None:
        checkout = make_git_repo(self.workspace / "frontend")
        (checkout / ".gitignore").write_text("/dist\n")
        artifact = _artifact_in(checkout, name="dist")
        self._some_process_exists()

        outcome = evict_artifacts(self._plan())

        assert not artifact.exists(), "an ignored build output is rebuilt by the next build"
        assert outcome.freed_bytes > 0

    def test_a_dist_git_does_not_ignore_as_a_whole_is_kept(self) -> None:
        checkout = make_git_repo(self.workspace / "action")
        (checkout / ".gitignore").write_text("dist/*.map\n")
        artifact = _artifact_in(checkout, name="dist")
        self._some_process_exists()

        plan = self._plan()
        evict_artifacts(plan)

        assert artifact.exists(), "a dist/ git does not ignore whole may be what the repo ships"
        assert any(str(artifact) in kept and "ignore" in kept for kept in plan.kept), plan.kept


class TestTrackedFilesInsideAnArtifact(_EvictionFixture):
    """A rebuild restores dependencies, never a file committed among them or an edit made to one."""

    _NAMES = ("node_modules", ".venv", ".nx", ".angular")

    def _checkout_with(self, name: str, shape: str) -> tuple[Path, Path]:
        checkout = make_git_repo(self.workspace / f"{shape}-{name.strip('.')}")
        artifact = _artifact_in(checkout, name=name)
        vendored = artifact / ("a/b" if shape == "nested" else "lib") / "vendored.js"
        vendored.parent.mkdir(parents=True, exist_ok=True)
        vendored.write_text("committed\n")
        if shape == "forced":
            (checkout / ".gitignore").write_text(f"{name}/\n")
            run_git(checkout, "add", ".gitignore")
        run_git(checkout, "add", "-f", str(vendored.relative_to(checkout)))
        run_git(checkout, "commit", "-qm", "vendor")
        if shape == "edited":
            vendored.write_text("an edit nobody committed\n")
        _age(*artifact.rglob("*"), artifact, checkout)
        return artifact, vendored

    def test_a_tracked_edited_nested_or_force_added_file_keeps_the_whole_directory(self) -> None:
        self._some_process_exists()
        planted = {
            (name, shape): self._checkout_with(name, shape)
            for name in self._NAMES
            for shape in ("tracked", "edited", "nested", "forced")
        }
        control = _artifact_in(make_git_repo(self.workspace / "control"), name="node_modules")

        plan = self._plan(idle_days=_IDLE_DAYS)
        evict_artifacts(plan)

        assert not control.exists(), "control: an untracked dependency tree still goes"
        for (name, shape), (artifact, vendored) in planted.items():
            with self.subTest(name=name, shape=shape):
                assert vendored.exists()
                expected = "an edit nobody committed\n" if shape == "edited" else "committed\n"
                assert vendored.read_text() == expected
                assert any(str(artifact) in kept and "git tracks files" in kept for kept in plan.kept)


class TestRebuildable(_EvictionFixture):
    """The "rebuildable" claim was asserted by the name set and never checked.

    ``_ARTIFACT_NAMES`` applies to every ``.git``-carrying directory under the scan
    roots, which includes scratch repos that never had a lockfile — and ``npm ci``
    refuses outright without one. There the documented recovery cannot restore what was
    removed, which is a different kind of loss from the one this pass advertises.
    """

    def test_a_lockfile_less_node_modules_is_kept(self) -> None:
        checkout = make_git_repo(self.workspace / "scratch")
        artifact = _artifact_in(checkout, name="node_modules", rebuildable=False)
        self._some_process_exists()

        plan = self._plan()
        evict_artifacts(plan)

        assert artifact.exists(), "npm ci refuses without a lockfile — this delete is not recoverable"
        assert any("rebuilds it" in kept for kept in plan.kept), plan.kept

    def test_a_node_modules_with_a_lockfile_is_evicted(self) -> None:
        """Anti-vacuity: the guard must key on the manifest, not withhold node_modules wholesale."""
        checkout = make_git_repo(self.workspace / "app")
        artifact = _artifact_in(checkout, name="node_modules")
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not artifact.exists()

    def test_a_manifest_less_venv_is_kept(self) -> None:
        checkout = make_git_repo(self.workspace / "scratch")
        artifact = _artifact_in(checkout, rebuildable=False)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert artifact.exists(), "uv sync needs a manifest to rebuild from"

    def test_a_hook_env_is_kept_on_a_pre_commit_config_alone(self) -> None:
        """A hook environment is a uv PROJECT environment, so only a uv manifest rebuilds it.

        Its name carries the platform, so the rebuild inputs are keyed by the PATTERN it
        matched — keyed by the raw name it would find no entry and read as a free cache.
        """
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, name=HOOK_ENV_NAME, rebuildable=False)
        (checkout / ".pre-commit-config.yaml").touch()
        _age(checkout, artifact)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert artifact.exists(), "a hook config rebuilds hooks, never the uv environment they run in"

    def test_a_globbed_rebuild_input_counts(self) -> None:
        """``requirements-dev.txt`` rebuilds a venv exactly as ``requirements.txt`` does."""
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, rebuildable=False)
        (checkout / "requirements-dev.txt").touch()
        _age(checkout, artifact)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not artifact.exists()

    def test_a_bun_text_lockfile_counts(self) -> None:
        """Bun >= 1.2 writes ``bun.lock``; only the older binary ``bun.lockb`` was listed."""
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, name="node_modules", rebuildable=False)
        (checkout / "bun.lock").touch()
        _age(checkout, artifact)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not artifact.exists()

    def test_a_build_cache_needs_no_manifest(self) -> None:
        """``.nx``/``.angular`` are regenerated by the next build unconditionally.

        Withholding them for a missing manifest would cost reclaim for no safety — there
        is no rebuild command to refuse.
        """
        checkout = make_git_repo(self.workspace / "scratch")
        artifact = _artifact_in(checkout, name=".nx", rebuildable=False)
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not artifact.exists()


class TestSizingBound(_EvictionFixture):
    """Sizing is an ``os.walk`` per candidate, inline in the tick beside two other jobs.

    Ordering the WHOLE eligible set by size paid for a walk of every candidate the pass
    was about to defer, with
    the remainder re-walked until the backlog drained.
    """

    def _three_eligible_checkouts(self) -> list[Path]:
        checkouts = [make_git_repo(self.workspace / f"wt-{n}") for n in range(3)]
        for checkout in checkouts:
            _artifact_in(checkout, name="node_modules")
        self._some_process_exists()
        return checkouts

    def test_only_a_bounded_prefix_is_sized(self) -> None:
        self._three_eligible_checkouts()
        real = artifact_sizing.dir_size_bytes

        with (
            patch.object(artifact_sizing, "MAX_SIZED_PER_PASS", 2),
            patch.object(artifact_sizing, "MAX_EVICTIONS_PER_PASS", 1),
            patch.object(artifact_sizing, "dir_size_bytes", side_effect=real) as sizing,
        ):
            plan = self._plan()

        assert sizing.call_count == 2, "the pass sized a candidate it was always going to defer"
        assert len(plan.candidates) == 1

    def test_what_the_bound_deferred_is_named_not_silently_dropped(self) -> None:
        self._three_eligible_checkouts()

        with patch.object(artifact_sizing, "MAX_SIZED_PER_PASS", 2):
            plan = self._plan()

        assert any("sizing bound" in line for line in plan.deferred), plan.deferred
        assert plan.considered == 3, "every artifact is still CONSIDERED; only the measuring is bounded"

    def test_a_bound_deferral_is_never_reported_as_a_safety_keep(self) -> None:
        """One count for both reads as a guard firing, and invites raising the idle window."""
        self._three_eligible_checkouts()

        with patch.object(artifact_sizing, "MAX_SIZED_PER_PASS", 2):
            plan = self._plan()

        assert plan.kept == (), "nothing was WITHHELD here — the remainder is only unmeasured"

    def test_the_bounded_prefix_is_deterministic_so_the_backlog_drains(self) -> None:
        """A prefix that moved each pass would churn: sized, deferred, re-sized, never evicted."""
        self._three_eligible_checkouts()

        with patch.object(artifact_sizing, "MAX_SIZED_PER_PASS", 2):
            first = {candidate.artifact for candidate in self._plan().candidates}
            second = {candidate.artifact for candidate in self._plan().candidates}

        assert first == second


class TestGuards(_EvictionFixture):
    def test_a_checkout_with_a_live_process_keeps_every_artifact(self) -> None:
        """THE guard. An artifact reads as idle by mtime — only the process says otherwise."""
        checkout = make_git_repo(self.workspace / "live")
        artifacts = [_artifact_in(checkout, name=name) for name in _EVICTABLE_ON_DISK]
        _age(checkout)
        self._process_working_in(checkout / "src")

        plan = self._plan()
        evict_artifacts(plan)

        assert [a for a in artifacts if not a.exists()] == []
        assert sum("live process" in kept for kept in plan.kept) == len(_EVICTABLE_ON_DISK)

    def test_an_unreadable_process_table_refuses_the_whole_pass(self) -> None:
        """Fail CLOSED: absence of a live process is the whole authority to delete."""
        checkout = make_git_repo(self.workspace / "clone")
        artifacts = [_artifact_in(checkout, name=name) for name in _EVICTABLE_ON_DISK]

        marker = self.workspace / ".dockerenv"
        marker.touch()
        with patch.object(process_table, "_CONTAINER_MARKERS", (marker,)):
            plan = self._plan()
            evict_artifacts(plan)

        assert plan.refusal, "a pass that cannot see the processes must say so, not return no candidates"
        assert plan.candidates == ()
        assert [a for a in artifacts if not a.exists()] == []

    def test_a_recently_touched_artifact_is_kept(self) -> None:
        checkout = make_git_repo(self.workspace / "fresh")
        artifact = _artifact_in(checkout, name="node_modules", dormant=False)
        self._some_process_exists()

        plan = self._plan()
        evict_artifacts(plan)

        assert artifact.exists()
        assert any("too recently" in kept for kept in plan.kept)

    def test_the_idle_window_narrows_every_name_not_just_venvs(self) -> None:
        aged = make_git_repo(self.workspace / "aged")
        fresh = make_git_repo(self.workspace / "fresh")
        dormant = _artifact_in(aged, name="node_modules")
        recent = _artifact_in(fresh, name="node_modules", dormant=False)
        self._some_process_exists()

        plan = self._plan(idle_days=1)

        assert [candidate.artifact for candidate in plan.candidates] == [dormant]
        assert any(str(recent) in kept and "too recently" in kept for kept in plan.kept)

    def test_an_artifact_whose_checkout_gained_a_process_after_planning_is_not_deleted(self) -> None:
        """Plan and delete are separated by the walks and prunes above."""
        checkout = make_git_repo(self.workspace / "gained")
        venv = _artifact_in(checkout)
        self._some_process_exists()

        plan = self._plan()
        assert [candidate.artifact for candidate in plan.candidates] == [venv], "the control: it was planned"
        self._process_working_in(checkout / "src", pid="4243")
        outcome = evict_artifacts(plan)

        assert venv.exists(), "an agent that arrived after planning must not have the floor pulled out"
        assert outcome.freed_bytes == 0
        assert any("a live process is working inside the checkout" in line for line in outcome.skipped)

    def test_a_process_table_that_stops_answering_after_planning_refuses_the_eviction(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        venv = _artifact_in(checkout)
        self._some_process_exists()

        plan = self._plan()
        assert plan.candidates, "the control: it was planned for eviction"
        with blinded_process_table(self.workspace / "gone"):
            outcome = evict_artifacts(plan)

        assert venv.exists(), "a table that went blind between planning and deleting authorises nothing"
        assert outcome.refusal

    def test_an_open_file_keeps_the_artifact_when_the_process_cwd_is_elsewhere(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, name="node_modules")
        self._process_working_in(self.workspace / "elsewhere")
        fd = self.host_proc / "4242" / "fd"
        fd.mkdir()
        (fd / "7").symlink_to(artifact / "lib" / "big.so")

        plan = self._plan()
        outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert outcome.freed_bytes == 0

    def test_a_same_user_pid_that_goes_mute_mid_batch_stops_deletion(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout)
        self._some_process_exists()
        plan = self._plan()
        hidden = self.host_proc / "2" / "fd" / "0"
        hidden.parent.mkdir(parents=True)
        hidden.symlink_to(self.workspace / "unknown")
        readlink = Path.readlink
        unreadable = PermissionError()

        def _readlink(path: Path) -> Path:
            if path == hidden:
                raise unreadable
            return readlink(path)

        with patch.object(Path, "readlink", _readlink):
            outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert "pid 2" in outcome.refusal

    def test_a_same_user_pid_that_is_mute_at_plan_time_refuses_the_pass(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout)
        self._some_process_exists()
        hidden = self.host_proc / "2" / "fd" / "0"
        hidden.parent.mkdir(parents=True)
        hidden.symlink_to(self.workspace / "unknown")
        readlink = Path.readlink

        def _readlink(path: Path) -> Path:
            if path == hidden:
                raise PermissionError
            return readlink(path)

        with patch.object(Path, "readlink", _readlink):
            plan = self._plan()

        assert artifact.exists()
        assert plan.candidates == ()
        assert "pid 2" in plan.refusal


class TestDeleteTimeIdentity(_EvictionFixture):
    def test_a_replaced_artifact_directory_is_not_deleted(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, name="node_modules")
        self._some_process_exists()
        plan = self._plan()
        artifact.rename(checkout / "node_modules.before-plan")
        replacement = _artifact_in(checkout, name="node_modules")

        outcome = evict_artifacts(plan)

        assert replacement.exists()
        assert outcome.freed_bytes == 0
        assert outcome.skipped

    def test_a_replaced_checkout_is_not_deleted(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        _artifact_in(checkout, name="node_modules")
        self._some_process_exists()
        plan = self._plan()
        checkout.rename(self.workspace / "clone.before-plan")
        replacement_checkout = make_git_repo(checkout)
        replacement = _artifact_in(replacement_checkout, name="node_modules")

        outcome = evict_artifacts(plan)

        assert replacement.exists()
        assert outcome.freed_bytes == 0
        assert outcome.skipped

    def test_an_artifact_that_lost_its_rebuild_input_is_not_deleted(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, name="node_modules")
        self._some_process_exists()
        plan = self._plan()
        (checkout / "package-lock.json").unlink()

        outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert outcome.freed_bytes == 0
        assert any("rebuild" in line for line in outcome.skipped)

    def test_a_swap_between_authorisation_and_deletion_does_not_remove_the_replacement(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, name="node_modules")
        self._some_process_exists()
        plan = self._plan()
        displaced = checkout / "node_modules.displaced"
        sentinel = artifact / "replacement.txt"
        real_open = artifact_removal.os.open
        swapped = False

        def _swap() -> None:
            nonlocal swapped
            if swapped:
                return
            artifact.rename(displaced)
            artifact.mkdir()
            sentinel.write_text("new", encoding="utf-8")
            swapped = True

        def _open(path: str | Path, flags: int, *args: object, **kwargs: object) -> int:
            descriptor = real_open(path, flags, *args, **kwargs)
            if Path(path) == Path(artifact.name) and kwargs.get("dir_fd") is not None:
                _swap()
            return descriptor

        with patch.object(artifact_removal.os, "open", side_effect=_open):
            outcome = evict_artifacts(plan)

        assert swapped
        assert sentinel.read_text(encoding="utf-8") == "new"
        assert outcome.freed_bytes == 0
        assert outcome.skipped


class TestSubmoduleSafety(_EvictionFixture):
    def test_a_submodule_refuses_eviction_until_parent_liveness_is_modeled(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        source = make_git_repo(self.workspace / "submodule-source")
        run_git(
            checkout,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(source),
            "vendor/dependency",
        )
        submodule = checkout / "vendor" / "dependency"
        artifact = _artifact_in(submodule, name="node_modules")
        self._process_working_in(checkout / "src")

        plan = self._plan()
        outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert all(candidate.checkout != submodule for candidate in plan.candidates)
        assert plan.refusal
        assert any(str(submodule) in gap and "submodule" in gap for gap in plan.gaps)
        assert outcome.freed_bytes == 0


class TestEnumerationGap(_EvictionFixture):
    """After the shared-target guard, a gap costs SAFETY — the link set comes from that scan.

    The module used to claim a missed checkout is "simply never a candidate", which was
    true while every guard read the candidate's own checkout. The structural guard reads
    the WHOLE population: an unreadable region hides links, and a shared target whose
    linking worktrees all sit in that region is deleted, dangling every link at once.
    """

    def _gap(self, *checkouts: Path) -> AbstractContextManager[object]:
        registry = CheckoutRegistry(frozenset(str(path) for path in checkouts), ("could not scan somewhere",))
        return patch(f"{_POPULATION}.scan_checkout_paths", return_value=registry)

    def _linked_worktree(self, clone: Path, path: Path) -> Path:
        run_git(clone, "worktree", "add", "-q", "-b", path.name, str(path))
        return path

    def test_a_gap_refuses_the_pass(self) -> None:
        clone = make_git_repo(self.workspace / "clone")
        worktree = self._linked_worktree(clone, self.workspace / "wt-1234")
        _artifact_in(worktree, name="node_modules")
        self._some_process_exists()

        with self._gap(clone, worktree):
            plan = self._plan()

        assert plan.gaps, "what went unread is reported"
        assert plan.refusal
        assert plan.candidates == ()

    def test_a_git_file_cannot_make_a_partial_enumeration_deletable(self) -> None:
        clone = make_git_repo(self.workspace / "clone")
        worktree = self._linked_worktree(clone, self.workspace / "wt-1234")
        artifact = _artifact_in(worktree, name="node_modules")
        self._some_process_exists()

        with self._gap(clone, worktree):
            plan = self._plan()
            outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert plan.refusal
        assert outcome.freed_bytes == 0

    def test_a_gap_keeps_a_clones_artifact_because_a_hidden_link_cannot_be_ruled_out(self) -> None:
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules")
        self._some_process_exists()

        with self._gap(clone):
            plan = self._plan()
            outcome = evict_artifacts(plan)

        assert shared.exists(), "an unread region can hold the only link at this tree"
        assert outcome.freed_bytes == 0
        assert plan.refusal

    def test_the_same_clone_artifact_is_evicted_once_the_enumeration_is_complete(self) -> None:
        """The RED control: without the gap this is ordinary reclaim, so the keep is the GAP's doing."""
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules")
        self._some_process_exists()

        evict_artifacts(self._plan())

        assert not shared.exists()


class TestGuardIsPerDeletionNotPerBatch(_EvictionFixture):
    """The window the guard must cover is the DELETE LOOP, not just plan-to-first-delete.

    ``TestGuards``' two after-planning cases each plan ONE candidate, so a snapshot taken
    once at the top of :func:`evict_artifacts` satisfies them: the change they observe
    lands before the only ``rmtree``. A batch is up to 50 ``rmtree`` calls over trees
    reaching tens of GB, so the loop itself is LONGER than the plan-to-delete window
    — and an agent that starts work, or a ``worktree provision`` that
    plants a link, between candidate #1 and candidate #2 is judged against a table read
    minutes earlier.
    """

    def _two_candidates(self, second: str) -> tuple[Path, Path, Path]:
        """A large artifact evicted first, and a smaller one in *second* reached after it."""
        first = make_git_repo(self.workspace / "aaa-first")
        big = _artifact_in(first, size=200_000)
        later = make_git_repo(self.workspace / second)
        small = _artifact_in(later, name="node_modules", size=1_000)
        self._some_process_exists()
        return big, later, small

    def _evict_planting_after_the_first_delete(
        self,
        plan: ArtifactEvictionPlan,
        plant: Callable[[], object],
    ) -> EvictionOutcome:
        """Run the batch, firing *plant* after candidate #1 is removed."""
        real_remove = artifact_eviction._remove_anchored_candidate
        removed: list[Path] = []

        def _remove(candidate: ArtifactCandidate, **kwargs: float | None) -> str:
            reason = real_remove(candidate, **kwargs)
            if not reason:
                removed.append(candidate.artifact)
            if len(removed) == 1:
                plant()
            return reason

        with patch.object(artifact_eviction, "_remove_anchored_candidate", side_effect=_remove):
            return evict_artifacts(plan)

    def test_a_process_that_arrives_mid_batch_still_stops_the_next_deletion(self) -> None:
        big, later, small = self._two_candidates("live-later")

        plan = self._plan()
        assert [candidate.artifact for candidate in plan.candidates] == [big, small], "the control: both planned"
        outcome = self._evict_planting_after_the_first_delete(
            plan,
            lambda: self._process_working_in(later / "src", pid="4243"),
        )

        assert not big.exists(), "the control: candidate #1 was reclaimed"
        assert small.exists(), "an agent that arrived mid-batch must not have the floor pulled out"
        assert any("a live process is working inside the checkout" in line for line in outcome.skipped), outcome.skipped

    def test_a_link_planted_mid_batch_still_protects_its_target(self) -> None:
        big, _later, shared = self._two_candidates("clone")
        worktree = make_git_repo(self.workspace / "wt-9999")

        plan = self._plan()
        assert [candidate.artifact for candidate in plan.candidates] == [big, shared], "the control: both planned"
        outcome = self._evict_planting_after_the_first_delete(
            plan,
            lambda: (worktree / "node_modules").symlink_to(shared),
        )

        assert not big.exists(), "the control: candidate #1 was reclaimed"
        assert shared.exists(), "a link planted mid-batch must be honoured before the NEXT delete"
        assert any(str(shared) in line for line in outcome.skipped), outcome.skipped

    def test_a_writer_after_the_final_scan_cannot_leave_a_dangling_link(self) -> None:
        """A writer arriving after the final scan cannot leave a dangling dependency."""
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules")
        worktree = make_git_repo(self.workspace / "wt-created-during-delete")
        self._some_process_exists()
        plan = self._plan()
        real_remove = artifact_eviction._remove_anchored_candidate
        writer_started = Event()
        writer_finished = Event()
        writers: list[Thread] = []

        def _plant_dependency() -> None:
            writer_started.set()
            with artifact_source_lock(shared, blocking=True) as locked:
                if locked and shared.is_dir():
                    (worktree / "node_modules").symlink_to(shared)
            writer_finished.set()

        def _plant_then_remove(candidate: ArtifactCandidate, **kwargs: float | None) -> str:
            writer = Thread(target=_plant_dependency)
            writers.append(writer)
            writer.start()
            assert writer_started.wait(timeout=1)
            writer_finished.wait(timeout=0.1)
            return real_remove(candidate, **kwargs)

        with patch.object(artifact_eviction, "_remove_anchored_candidate", side_effect=_plant_then_remove):
            outcome = evict_artifacts(plan)

        for writer in writers:
            writer.join(timeout=1)
        link = worktree / "node_modules"
        assert not link.is_symlink(), "a writer that lost the lock race must not leave a dangling dependency"
        assert not shared.exists(), "the deletion that acquired the artifact lock first may complete"
        assert outcome.evicted == (str(shared),)

    def test_an_artifact_locked_by_provisioning_is_skipped(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout, name="node_modules")
        self._some_process_exists()
        plan = self._plan()

        with artifact_source_lock(artifact, blocking=True) as locked:
            assert locked
            outcome = evict_artifacts(plan)

        assert artifact.exists()
        assert outcome.evicted == ()
        assert any("busy or could not be locked" in line for line in outcome.skipped)

    def test_a_checkout_created_mid_batch_can_protect_the_next_target(self) -> None:
        big, _later, shared = self._two_candidates("clone")

        def _create_checkout_and_link() -> None:
            worktree = make_git_repo(self.workspace / "wt-created-after-plan")
            (worktree / "node_modules").symlink_to(shared)

        plan = self._plan()
        assert [candidate.artifact for candidate in plan.candidates] == [big, shared]
        outcome = self._evict_planting_after_the_first_delete(plan, _create_checkout_and_link)

        assert not big.exists()
        assert shared.exists()
        assert any(str(shared) in line for line in outcome.skipped)

    def test_an_enumeration_gap_opening_mid_batch_stops_remaining_deletes(self) -> None:
        big, later, small = self._two_candidates("later")
        plan = self._plan()

        def _open_gap() -> None:
            (later / ".nx").symlink_to(later / ".nx")

        outcome = self._evict_planting_after_the_first_delete(plan, _open_gap)

        assert not big.exists()
        assert small.exists()
        assert outcome.refusal


class TestCap(_EvictionFixture):
    def test_the_cap_spends_its_budget_on_the_largest_and_reports_what_it_deferred(self) -> None:
        """First-come selection let a pass burn its whole budget on kilobyte candidates."""
        checkout = make_git_repo(self.workspace / "clone")
        sizes = {".venv": 1_000, HOOK_ENV_NAME: 5_000, "node_modules": 9_000, ".nx": 3_000, ".angular": 7_000}
        artifacts = {name: _artifact_in(checkout, name=name, size=size) for name, size in sizes.items()}
        _age(checkout)
        self._some_process_exists()

        with patch.object(artifact_sizing, "MAX_EVICTIONS_PER_PASS", 2):
            plan = self._plan()

        assert [candidate.artifact for candidate in plan.candidates] == [
            artifacts["node_modules"],
            artifacts[".angular"],
        ], "the two largest, in descending size order"
        assert sum("per-pass cap" in line for line in plan.deferred) == 3
        assert plan.kept == (), "a cap deferral is not a safety keep"


class TestThePassIsNotItsOwnWitness(_EvictionFixture):
    """A reaper never counts its own descriptors as somebody else's work.

    ``artifact_source_lock`` opens the candidate as a directory fd and keeps it
    through the delete-time liveness read, so a table that folds THIS process's
    ``fd`` entries in answers "a live process is working inside the checkout" for
    every candidate — a guard stop that reads as correct while the pass reclaims
    nothing on every host whose table is readable at all.
    """

    def test_this_passs_own_lock_descriptor_does_not_keep_the_artifact(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout)
        self._some_process_exists()
        holding(self.this_process, artifact)

        outcome = evict_artifacts(self._plan())

        assert not artifact.exists(), "the pass read its own deletion lock as another process's work"
        assert outcome.evicted == (str(artifact),)

    def test_another_process_holding_the_same_descriptor_still_keeps_it(self) -> None:
        """The control: an fd on the artifact is decisive — it is only WHOSE fd that differs."""
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout)
        self._some_process_exists()
        holding(self.host_proc / "7777", artifact)

        plan = self._plan()
        evict_artifacts(plan)

        assert artifact.exists()
        assert any("a live process is working inside the checkout" in line for line in plan.kept)

    def test_a_table_that_will_not_say_which_process_this_is_refuses_the_pass(self) -> None:
        """Without that answer this pass's own descriptors are indistinguishable from anyone's."""
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout)
        self._some_process_exists()
        (self.host_proc / "self").unlink()

        plan = self._plan()

        assert plan.refusal
        assert plan.candidates == ()
        assert artifact.exists()


class TestSameUserMutePidRefusesEviction(_EvictionFixture):
    def test_a_pid_this_uid_cannot_read_refuses_the_pass(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout)
        self._some_process_exists()
        mute = self.host_proc / "12" / "fd"
        mute.mkdir(parents=True)
        (mute / "0").write_bytes(b"")  # listable, unresolvable: the shape 35 of 325 host pids present

        plan = self._plan()
        outcome = evict_artifacts(plan)

        assert "pid 12" in plan.refusal
        assert plan.candidates == ()
        assert artifact.exists()
        assert outcome.freed_bytes == 0


class TestTheVenueBoundsThePopulation(TestCase):
    """Only checkouts under the roots this venue provisions into are ever candidates.

    Inside the container a registered row's parent put the whole host workspace in scope,
    where a host agent's working directory is invisible to the container's process table.
    """

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self.venue = tmp_path / "venue"
        self.outside = tmp_path / "outside"
        host_proc = tmp_path / "host-proc"
        host_proc.mkdir()
        self.enterContext(patch.object(process_table, "_HOST_PROC_ROOT", host_proc))
        this_process_in(host_proc)
        (host_proc / "4242").mkdir()
        (host_proc / "4242" / "cwd").symlink_to(tmp_path / "idle")
        self.enterContext(patch(f"{_REGISTRY}.Path.home", return_value=tmp_path / "home"))
        self.enterContext(patch(f"{_REGISTRY}.Path.cwd", return_value=tmp_path / "nowhere"))
        self.enterContext(patch(f"{_POPULATION}.clone_root", return_value=self.venue))
        self.enterContext(patch(f"{_POPULATION}.canonical_worktree_root", return_value=self.venue))

    def test_a_registered_checkout_outside_the_venue_is_never_a_candidate(self) -> None:
        ours = _artifact_in(make_git_repo(self.venue / "clone"))
        host_checkout = make_git_repo(self.outside / "host-checkout")
        theirs = _artifact_in(host_checkout)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/1")
        row = Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="org/repo", branch="b", extra={"worktree_path": str(host_checkout)}
        )

        plan = plan_artifact_eviction(self.venue, idle_days=1)

        assert [candidate.artifact for candidate in plan.candidates] == [ours]
        assert theirs not in {candidate.artifact for candidate in plan.candidates}
        assert any(f"#{row.pk}" in note and "skipped" in note for note in plan.excluded)


class TestThePassBudget(_EvictionFixture):
    """The pass ends inside its budget with what it did recorded, never by the tick's kill."""

    def test_a_walk_the_budget_cuts_short_refuses_as_a_recorded_gap(self) -> None:
        _artifact_in(make_git_repo(self.workspace / "clone"))
        self._some_process_exists()

        plan = plan_artifact_eviction(self.workspace, idle_days=1, budget_seconds=0)

        assert plan.candidates == ()
        assert "budget" in plan.refusal

    def test_sizing_the_budget_cuts_short_is_deferred_not_kept(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        first, second = _artifact_in(checkout, name=".nx"), _artifact_in(checkout, name=".angular")
        self._some_process_exists()
        clock = [0.0]

        def size_and_spend_the_budget(_directory: Path) -> int:
            clock[0] += 100
            return 1

        with (
            patch("time.monotonic", lambda: clock[0]),
            patch.object(artifact_sizing, "dir_size_bytes", side_effect=size_and_spend_the_budget),
        ):
            plan = plan_artifact_eviction(self.workspace, idle_days=1, budget_seconds=50)

        assert [candidate.artifact for candidate in plan.candidates] == [second]
        assert any(str(first) in line and "budget" in line for line in plan.deferred)
        assert plan.kept == ()

    def test_a_spent_budget_stops_the_batch_before_any_removal(self) -> None:
        artifact = _artifact_in(make_git_repo(self.workspace / "clone"))
        self._some_process_exists()
        plan = self._plan()
        assert plan.candidates, "control: the artifact is a candidate with no budget"

        with patch.object(artifact_eviction, "_remove_anchored_candidate") as remove:
            outcome = evict_artifacts(dataclasses.replace(plan, deadline=time.monotonic() - 1))

        remove.assert_not_called()
        assert artifact.exists()
        assert outcome.refusal.startswith("the pass's time budget ran out;"), outcome.refusal

    def test_a_delete_the_budget_interrupts_is_moved_aside_and_finished_next_pass(self) -> None:
        checkout = make_git_repo(self.workspace / "clone")
        artifact = _artifact_in(checkout)
        for index in range(5):
            (artifact / f"blob-{index}").write_bytes(b"x" * 100)
        _age(artifact, checkout)
        self._some_process_exists()
        plan = dataclasses.replace(self._plan(), deadline=1_000.0)
        readings = iter([0.0] * 4)

        with patch.object(artifact_removal.time, "monotonic", side_effect=lambda: next(readings, 2_000.0)):
            outcome = evict_artifacts(plan)

        (leftover,) = [entry for entry in checkout.iterdir() if entry.name.startswith(EVICTED_PREFIX)]
        assert not artifact.exists(), "the artifact leaves its path whole, never half-deleted in place"
        assert any("budget ran out mid-delete" in line for line in outcome.skipped), outcome.skipped

        follow_up = self._plan()
        assert follow_up.leftovers == (leftover,)
        allocated_bytes = allocated_space(leftover)
        finished = evict_artifacts(follow_up)

        assert not leftover.exists()
        assert finished.freed_bytes == allocated_bytes > 0

    def test_deletions_refresh_the_reading_without_re_walking_the_population(self) -> None:
        first = _artifact_in(make_git_repo(self.workspace / "aaa"), size=9_000)
        second = _artifact_in(make_git_repo(self.workspace / "bbb"), size=1_000)
        self._some_process_exists()
        plan = self._plan()

        with (
            patch(f"{_POPULATION}.scan_checkout_paths") as population_walk,
            patch("teatree.core.cleanup.artifact_protection.scan_checkout_paths") as protection_walk,
        ):
            outcome = evict_artifacts(plan)

        assert set(outcome.evicted) == {str(first), str(second)}
        population_walk.assert_not_called()
        protection_walk.assert_not_called()


class TestProtectorsReachBeyondTheCandidates(_EvictionFixture):
    """Narrowing what may be deleted must never narrow what protects it."""

    def _kept_as_shared(self, plan: ArtifactEvictionPlan, artifact: Path) -> bool:
        return any(line.startswith(f"{artifact}:") and "symlink resolves here" in line for line in plan.kept)

    def test_a_nested_clones_link_protects_the_outer_checkouts_artifact(self) -> None:
        outer = make_git_repo(self.workspace / "outer")
        shared = _artifact_in(outer, name="node_modules")
        nested = make_git_repo(outer / "scratch" / "inner")
        (nested / "node_modules").symlink_to(shared)
        self._some_process_exists()

        plan = self._plan()
        evict_artifacts(plan)

        assert shared.exists()
        assert self._kept_as_shared(plan, shared), plan.kept

    def test_a_worktree_registered_outside_the_roots_protects_its_target(self) -> None:
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules")
        elsewhere = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "host-wt"
        run_git(clone, "worktree", "add", "-q", "-b", "host-wt", str(elsewhere))
        (elsewhere / "node_modules").symlink_to(shared)
        self._some_process_exists()

        plan = self._plan()
        evict_artifacts(plan)

        assert shared.exists()
        assert self._kept_as_shared(plan, shared), plan.kept

    def test_a_link_spelled_differently_from_the_candidate_still_protects_it(self) -> None:
        clone = make_git_repo(self.workspace / "clone")
        shared = _artifact_in(clone, name="node_modules")
        other_spelling = self.workspace / "CLONE" / "node_modules"
        if not other_spelling.exists():
            pytest.skip("needs a case-insensitive filesystem to reach one directory under two spellings")
        (make_git_repo(self.workspace / "wt") / "node_modules").symlink_to(other_spelling)
        self._some_process_exists()

        plan = self._plan()

        assert self._kept_as_shared(plan, shared), plan.kept
