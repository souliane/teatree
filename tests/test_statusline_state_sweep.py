"""Stale statusline-state file sweep.

The hook writes per-session state files into ``/tmp/claude-statusline/``
(``<session>.skills``, ``.agents``, ``.crons`` …). Sessions end without
cleaning them up, so the directory accumulates 100+ stale files over
time. A throttled mtime sweep on the state-write path removes files older
than the retention window so the directory stays bounded.
"""

import os
import shutil
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.scripts import state_files
from hooks.scripts.resume_admission import live_restored_agents
from hooks.scripts.state_files import _STATE_FILE_MAX_AGE_SECONDS, _sweep_stale_state_files, ensure_state_dir


@pytest.fixture(autouse=True)
def _isolate_state_dir(tmp_path: Path):
    original = state_files.STATE_DIR
    state_files.STATE_DIR = tmp_path / "state"
    state_files.STATE_DIR.mkdir(parents=True, exist_ok=True)
    yield
    state_files.STATE_DIR = original


def _touch(name: str, *, age_seconds: float) -> Path:
    path = state_files.STATE_DIR / name
    path.write_text("x", encoding="utf-8")
    mtime = time.time() - age_seconds
    os.utime(path, (mtime, mtime))
    return path


class TestSweepStaleStateFiles:
    def test_removes_files_older_than_retention(self) -> None:
        stale = _touch("old-session.skills", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        _sweep_stale_state_files()
        assert not stale.exists()

    def test_keeps_recent_files(self) -> None:
        fresh = _touch("live-session.skills", age_seconds=60)
        _sweep_stale_state_files()
        assert fresh.exists()

    def test_keeps_file_exactly_at_boundary(self) -> None:
        boundary = _touch("boundary.skills", age_seconds=_STATE_FILE_MAX_AGE_SECONDS - 60)
        _sweep_stale_state_files()
        assert boundary.exists()

    def test_sweep_does_not_remove_the_throttle_sentinel_itself(self) -> None:
        # The sentinel is refreshed by the sweep, so it must survive even
        # though a sweep just ran.
        _sweep_stale_state_files()
        sentinel = state_files.STATE_DIR / state_files._SWEEP_SENTINEL
        assert sentinel.exists()

    def test_missing_dir_is_a_noop(self) -> None:
        shutil.rmtree(state_files.STATE_DIR)
        # Must not raise.
        _sweep_stale_state_files()

    def test_throttled_so_not_every_call_walks_the_dir(self) -> None:
        # First sweep runs and writes the sentinel; a second immediate call
        # is throttled (sentinel is fresh) and does NOT delete a file that
        # only just aged past the window between the two calls.
        _sweep_stale_state_files()
        stale = _touch("aged.skills", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        _sweep_stale_state_files()
        assert stale.exists(), "second call within the throttle window should skip the walk"


class TestSweepProtectsLiveReaderFiles:
    """``.crons`` must survive the sweep even when aged past the window.

    ``.crons`` is read live by the statusline (it derives readable loop names
    from the tracked cron/loop jobs), and its mtime only refreshes when the
    session re-registers a cron. An active long-lived session therefore keeps an
    aging ``.crons`` file. Sweeping it would blank the statusline's loop-name
    display for a session that is already running the loop.
    """

    def test_aged_crons_survives_sweep(self) -> None:
        crons = _touch("live-session.crons", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        _sweep_stale_state_files()
        assert crons.exists(), "an active session's .crons must survive the sweep"

    def test_aged_crons_content_is_intact_after_sweep(self) -> None:
        crons = state_files.STATE_DIR / "live-session.crons"
        crons.write_text('{"jobs": {"loop-tick": {"name": "inbox"}}}', encoding="utf-8")
        mtime = time.time() - (_STATE_FILE_MAX_AGE_SECONDS + 3600)
        os.utime(crons, (mtime, mtime))
        _sweep_stale_state_files()
        assert crons.exists()
        assert "loop-tick" in crons.read_text(encoding="utf-8")  # the statusline's live read still resolves

    def test_aged_teatree_active_survives_while_ephemeral_is_swept(self) -> None:
        teatree_active = _touch("live-session.teatree-active", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        ephemeral = _touch("live-session.loop-pending", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        _sweep_stale_state_files()
        assert teatree_active.exists(), (
            "an active session's .teatree-active gates loop auto-load (arming) by presence "
            "and is not re-touched for the life of a normal session; it must survive the sweep"
        )
        assert not ephemeral.exists(), (
            "an unprotected re-armed-on-demand marker of the same age must still be swept "
            "(proves the test is not vacuously protecting everything)"
        )


class TestSweepProtectsResumeAdmissionLedgers:
    """``.agents`` / ``.agents-stopped`` must age out TOGETHER, never independently.

    ``resume_admission.live_restored_agents`` reads the restored fleet as a SET DIFFERENCE
    of the two ledgers. A long-running session keeps dispatching (refreshing ``.agents``)
    while nothing has terminated in over the retention window (``.agents-stopped`` goes
    stale) — sweeping only the stopped ledger would reinstate the WHOLE append-only
    dispatch history as 'restored' on the next resume.
    """

    def test_aged_agents_survives_sweep(self) -> None:
        agents = _touch("live-session.agents", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        _sweep_stale_state_files()
        assert agents.exists(), "the dispatch ledger must survive the sweep"

    def test_aged_agents_stopped_survives_sweep(self) -> None:
        stopped = _touch("live-session.agents-stopped", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        _sweep_stale_state_files()
        assert stopped.exists(), "the stopped ledger must survive the sweep"

    def test_a_differentially_aged_pair_never_inflates_the_restored_count(self) -> None:
        """Reproduces the bug: a fresh dispatch ledger + a stale stopped ledger.

        Before the fix, sweeping deleted only the aged ``.agents-stopped`` file, so the
        next ``live_restored_agents`` read saw the full dispatch history as still-running.
        """
        session = "live-session"
        agents = state_files.STATE_DIR / f"{session}.agents"
        agents.write_text("".join(f"a{i:04d}\tdid a thing\n" for i in range(14)), encoding="utf-8")
        stopped = _touch(f"{session}.agents-stopped", age_seconds=_STATE_FILE_MAX_AGE_SECONDS + 3600)
        stopped.write_text("".join(f"a{i:04d}\n" for i in range(12)), encoding="utf-8")
        stopped_mtime = time.time() - (_STATE_FILE_MAX_AGE_SECONDS + 3600)
        os.utime(stopped, (stopped_mtime, stopped_mtime))

        before = live_restored_agents(session)
        _sweep_stale_state_files()
        after = live_restored_agents(session)

        assert before == 2, "sanity: 12 of 14 dispatched agents already terminated"
        assert after == before, "the sweep must never change the restored count of a live session"


class TestEnsureStateDirRunsSweep:
    def test_ensure_state_dir_invokes_sweep(self) -> None:
        with patch.object(state_files, "_sweep_stale_state_files") as sweep:
            ensure_state_dir()
        sweep.assert_called_once()
