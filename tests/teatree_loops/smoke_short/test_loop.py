"""The short smoke tier runs every night on its own loop row, and what it files says it ran on a schedule."""

from unittest.mock import patch

import pytest

from teatree.config.seed_defaults import shipped_seed_table
from teatree.core.backend_factory import OverlayBackends
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.base import ScanSignal
from teatree.loops.registry import mini_loop_named
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.smoke_short_tier import BUDGET_SECONDS, LOST_RUNNER
from tests._smoke_host_kit import FakeHost

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("factory_scene", "private_forge_projects", "smoke_filing_allowed"),
]

_LOOP = "smoke_short"


def _tick(host: FakeHost, *, overlay_name: str = FACTORY_OVERLAY) -> list[ScanSignal]:
    loop = mini_loop_named(_LOOP)
    assert loop is not None, f"no {_LOOP} loop is registered"
    backend = OverlayBackends(name=overlay_name, hosts=(host,), overlay=get_overlay(FACTORY_OVERLAY))
    return [signal for job in loop.build_jobs(backends=[backend]) for signal in job.scanner.scan()]


class TestTheNightlyShortTier:
    def test_the_daily_row_runs_the_tier_and_a_failed_step_files_its_ticket_as_started_on_a_schedule(self) -> None:
        host = FakeHost()

        with patch.dict(BUDGET_SECONDS, {LOST_RUNNER: 0.0}):
            [signal] = _tick(host)

        (filed,) = host.created
        assert str(filed["body"]).splitlines()[0].endswith(f"-short-nightly/{LOST_RUNNER}")
        assert "started on a schedule" in str(filed["body"])
        assert signal.summary.endswith("2 of 3 steps worked, 1 fix tickets filed")
        row = shipped_seed_table("loops")[_LOOP]
        assert (row["delay_seconds"], str(row["daily_at"])) == (86400, "01:00:00")

    def test_another_overlay_runs_no_tier(self) -> None:
        host = FakeHost()

        assert _tick(host, overlay_name="unrelated") == []
        assert host.created == []
