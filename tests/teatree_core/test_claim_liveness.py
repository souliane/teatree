"""A lapsed lease is evidence about the LEASE, not about the run still driving it."""

import os
import threading
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

import teatree.utils.singleton as singleton_mod
from teatree.agents.runner_watchdog import WATCHDOG_MAX_RUNTIME_SECONDS
from teatree.core import loop_lease_liveness as liveness
from teatree.core.claim_liveness import (
    DRIVE_MARKER_GRACE,
    ClaimOwner,
    current_owner,
    driving,
    executing_owner_reason,
    holder_confirmed_dead,
    owner_is_executing,
    reset_driving_registry,
)
from teatree.core.loop_lease_liveness import reader_pid_namespace as real_reader_namespace

#: A pinned reader namespace, so "this process" and "a foreign namespace" are both
#: decidable whatever procfs the test host exposes.
_READER_NS = "pid:[4026531836]"
_OTHER_NS = "pid:[4026999999]"

_TASK = 77

#: The reader's clock, pinned so the drive-marker grace is decidable rather than
#: relative to whenever the suite happens to run.
_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


@contextmanager
def pinned_reader_namespace() -> Generator[None]:
    """Pin the seam the liveness DECISIONS share; `current_owner` binds its own and is not pinned."""
    with patch.object(liveness, "reader_pid_namespace", return_value=_READER_NS):  # patch-binding: defining-module
        yield


@pytest.fixture(autouse=True)
def _pin_reader_namespace() -> Iterator[None]:
    with pinned_reader_namespace():
        yield


def this_process(**overrides: object) -> ClaimOwner:
    fields: dict[str, object] = {"owner_pid": os.getpid(), "owner_pid_namespace": _READER_NS}
    fields.update(overrides)
    return ClaimOwner(**fields)


class TestOwnerIsExecuting:
    def test_a_task_this_process_is_driving_is_executing(self) -> None:
        with driving(_TASK):
            assert owner_is_executing(this_process(), _TASK, now=_NOW)

    def test_a_lapsed_lease_is_not_part_of_the_evidence(self) -> None:
        """The whole point: nothing about the lease enters this decision."""
        with driving(_TASK):
            assert owner_is_executing(this_process(), _TASK, now=_NOW)

    def test_a_task_nothing_is_driving_is_not_executing(self) -> None:
        """A crashed job leaves the worker alive; its row must still reclaim normally."""
        assert not owner_is_executing(this_process(), _TASK, now=_NOW)

    def test_the_registry_is_released_even_when_the_drive_raises(self) -> None:
        boom = RuntimeError("drive died")
        with pytest.raises(RuntimeError, match="drive died"), driving(_TASK):
            raise boom

        assert not owner_is_executing(this_process(), _TASK, now=_NOW)

    def test_a_different_task_is_not_executing(self) -> None:
        with driving(_TASK):
            assert not owner_is_executing(this_process(), _TASK + 1, now=_NOW)

    def test_an_owner_in_another_process_is_not_executing(self) -> None:
        """Nothing here can see whether that process is driving, so it gets the lease verdict."""
        with driving(_TASK):
            assert not owner_is_executing(this_process(owner_pid=os.getpid() + 1), _TASK, now=_NOW)

    def test_no_recorded_owner_is_not_executing(self) -> None:
        with driving(_TASK):
            assert not owner_is_executing(this_process(owner_pid=None), _TASK, now=_NOW)

    def test_a_matching_pid_from_another_namespace_is_not_executing(self) -> None:
        """An equal integer in a foreign namespace is a collision, not this process."""
        with driving(_TASK):
            assert not owner_is_executing(this_process(owner_pid_namespace=_OTHER_NS), _TASK, now=_NOW)

    def test_the_registry_is_visible_across_threads(self) -> None:
        """The sweeps run on the ``loops`` executor thread; the drive runs on ``default``."""
        seen: list[bool] = []
        with driving(_TASK):
            probe = threading.Thread(target=lambda: seen.append(owner_is_executing(this_process(), _TASK, now=_NOW)))
            probe.start()
            probe.join()

        assert seen == [True]


class TestClaimOwnerReading:
    def test_of_reads_the_owner_columns_off_a_row(self) -> None:
        class Row:
            owner_pid = 4321
            owner_pid_namespace = _READER_NS

        assert ClaimOwner.of(Row()) == ClaimOwner(4321, _READER_NS)

    def test_of_degrades_a_row_missing_the_columns_to_no_evidence(self) -> None:
        assert ClaimOwner.of(object()) == ClaimOwner(None, "")

    def test_current_owner_reports_this_process(self) -> None:
        """``current_owner`` binds the real seam at import, so the pin above does not reach it."""
        pid, namespace = current_owner()
        assert pid == os.getpid()
        assert namespace == real_reader_namespace()

    def test_reason_names_the_pid_that_withheld_the_reap(self) -> None:
        assert "4321" in executing_owner_reason(ClaimOwner(4321, _READER_NS))


class TestResettingTheRegistry:
    def test_reset_clears_an_entry_a_test_leaked(self) -> None:
        """The conftest autouse roster's efficacy: pk-keyed entries must not outlive a test."""
        with pinned_reader_namespace():
            owner = ClaimOwner(os.getpid(), _READER_NS)
            with driving(_TASK):
                assert owner_is_executing(owner, _TASK, now=_NOW)
                reset_driving_registry()
                assert not owner_is_executing(owner, _TASK, now=_NOW)


#: A pid this test process is not, so :func:`this_process` never accidentally
#: shadows it — the cross-process tier only ever fires for a DIFFERENT pid.
_OTHER_PID = 999999
_SINCE = _NOW - timedelta(minutes=5)


def another_process(**overrides: object) -> ClaimOwner:
    fields: dict[str, object] = {
        "owner_pid": _OTHER_PID,
        "owner_pid_namespace": _READER_NS,
        "owner_driving_since": _SINCE,
    }
    fields.update(overrides)
    return ClaimOwner(**fields)


@pytest.fixture
def unreadable_process_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the host's real procfs out of tests that are not about the start-time check."""
    monkeypatch.setattr(singleton_mod.ProcessStart, "of", lambda _pid: None)


@pytest.mark.usefixtures("unreadable_process_start")
class TestOwnerIsExecutingCrossProcess:
    """The cross-process tier, exercised without the registry.

    ``reclaim_orphaned_claims``/``reap_stale_claims`` run in the loops_tick SUBPROCESS
    in production, a different interpreter from the one that drives headless work — so
    the in-memory ``driving`` registry (``TestOwnerIsExecuting`` above) is always empty
    there. This is the twin tier: ``owner_driving_since`` cross-checked against OS-level
    pid liveness. ``pid_alive`` and ``ProcessStart.of`` are the two OS probes, so they are
    the only things patched; the start time reads as unknown unless a test sets it.
    """

    def test_a_provably_alive_owner_with_a_driving_marker_is_executing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        assert owner_is_executing(another_process(), _TASK, now=_NOW)

    def test_a_provably_dead_owner_is_not_executing_even_with_a_stale_marker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A crash that skips drive_claim's finally leaves a stuck marker.

        The pid check is what still lets a genuinely dead owner's row reclaim normally.
        """
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: False)
        assert not owner_is_executing(another_process(), _TASK, now=_NOW)

    def test_no_driving_marker_is_not_executing_regardless_of_pid_liveness(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bare alive pid alone is no evidence.

        Trivially true in a single-worker deployment whether or not the job it
        claimed still exists.
        """
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        assert not owner_is_executing(another_process(owner_driving_since=None), _TASK, now=_NOW)

    def test_an_unattributable_namespace_is_not_executing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A pid recorded in a foreign namespace is no evidence, marker or not."""
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        assert not owner_is_executing(another_process(owner_pid_namespace=_OTHER_NS), _TASK, now=_NOW)

    def test_no_recorded_pid_is_not_executing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        assert not owner_is_executing(another_process(owner_pid=None), _TASK, now=_NOW)

    def test_a_pid_reused_by_a_process_started_after_the_drive_is_not_executing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A restarted container hands its new main process the dead one's pid."""
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        monkeypatch.setattr(singleton_mod.ProcessStart, "of", lambda _pid: _SINCE + timedelta(hours=1))
        assert not owner_is_executing(another_process(), _TASK, now=_NOW)

    def test_the_process_started_before_the_drive_is_still_executing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        monkeypatch.setattr(singleton_mod.ProcessStart, "of", lambda _pid: _SINCE - timedelta(hours=1))
        assert owner_is_executing(another_process(), _TASK, now=_NOW)

    def test_an_unreadable_start_time_keeps_the_marker_verdict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        monkeypatch.setattr(singleton_mod.ProcessStart, "of", lambda _pid: None)
        assert owner_is_executing(another_process(), _TASK, now=_NOW)

    def test_an_unavailable_probe_degrades_to_not_executing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No procfs / no probe importable: indeterminate must never widen the guard."""
        monkeypatch.delattr(singleton_mod, "pid_alive")
        assert not owner_is_executing(another_process(), _TASK, now=_NOW)


@pytest.mark.usefixtures("unreadable_process_start")
class TestDriveMarkerGrace:
    """The cross-process marker is bounded, so a skipped ``finally`` cannot pin a row forever.

    ``drive_claim`` writes ``owner_driving_since`` once and never renews it, so a hard kill
    (SIGKILL, an OOM kill) that skips the ``finally`` leaves it set. Trusted for as long as
    the pid probes alive, that stalls the row permanently the moment the OS hands the number
    to any long-lived process — the reap is withheld with nothing left to reap for.
    """

    def test_a_marker_past_the_grace_reaps_even_with_a_live_pid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        stale = _NOW - DRIVE_MARKER_GRACE - timedelta(seconds=1)

        assert not owner_is_executing(another_process(owner_driving_since=stale), _TASK, now=_NOW)

    def test_a_marker_inside_the_grace_still_withholds_the_reap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The control: the bound must not shorten the protection this check exists to give."""
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        fresh = _NOW - DRIVE_MARKER_GRACE + timedelta(seconds=1)

        assert owner_is_executing(another_process(owner_driving_since=fresh), _TASK, now=_NOW)

    def test_the_grace_outlasts_the_watchdogs_own_runtime_ceiling(self) -> None:
        """A drive the watchdog would not have interrupted must never be judged stale."""
        assert timedelta(seconds=WATCHDOG_MAX_RUNTIME_SECONDS) < DRIVE_MARKER_GRACE

    def test_the_in_process_tier_is_not_bounded_by_the_grace(self) -> None:
        """Registry membership is a fact a ``finally`` releases, not a timestamp that rots."""
        with driving(_TASK):
            assert owner_is_executing(this_process(), _TASK, now=_NOW + DRIVE_MARKER_GRACE * 10)

    def test_within_drive_grace_is_false_without_a_marker(self) -> None:
        assert not ClaimOwner(_OTHER_PID, _READER_NS).within_drive_grace(_NOW)


class TestHolderConfirmedDead:
    """The third-party-fail / occupancy-self-heal predicate — proof required, never a guess.

    The opposite bias from ``owner_is_executing`` above: every indeterminate case here
    resolves to "not confirmed dead" (keep the claim), not "not executing" (safe to reap).
    """

    def test_a_provably_alive_owner_in_a_proven_namespace_is_not_confirmed_dead(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: True)
        assert not holder_confirmed_dead(another_process())

    def test_a_provably_dead_owner_in_a_proven_namespace_is_confirmed_dead(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: False)
        assert holder_confirmed_dead(another_process())

    def test_an_unproven_namespace_is_never_confirmed_dead_even_with_a_dead_pid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pid recorded in a foreign namespace is no evidence — never a false "dead"."""
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: False)
        assert not holder_confirmed_dead(another_process(owner_pid_namespace=_OTHER_NS))

    def test_no_recorded_pid_is_never_confirmed_dead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(singleton_mod, "pid_alive", lambda _pid: False)
        assert not holder_confirmed_dead(another_process(owner_pid=None))

    def test_an_unavailable_probe_degrades_to_not_confirmed_dead(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No procfs / no probe importable: indeterminate must never widen a THIRD-PARTY release."""
        monkeypatch.delattr(singleton_mod, "pid_alive")
        assert not holder_confirmed_dead(another_process())
