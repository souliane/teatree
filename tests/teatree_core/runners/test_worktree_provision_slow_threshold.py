"""A provision whose total runs past ten minutes alerts the owner out of band; a faster one stays quiet."""

from unittest.mock import MagicMock, patch

from teatree.core.provision.provision_report import ProvisionReport, StepResult
from teatree.core.runners.worktree_provision import PROVISION_SLOW_THRESHOLD_SECONDS, WorktreeProvisionRunner

_RUNNER = "teatree.core.runners.worktree_provision"


def _persist(seconds: float) -> MagicMock:
    report = ProvisionReport(steps=[StepResult(name="migrate", success=True, duration=seconds)])
    runner = WorktreeProvisionRunner(MagicMock(), overlay=MagicMock())
    with patch(f"{_RUNNER}.alert_provision_user") as alert:
        runner._persist_report(report)
    return alert


def test_a_provision_past_the_threshold_alerts_naming_it() -> None:
    alert = _persist(PROVISION_SLOW_THRESHOLD_SECONDS + 1)

    assert alert.call_args.kwargs["detail"].endswith(f"exceeded the {PROVISION_SLOW_THRESHOLD_SECONDS}s threshold")


def test_a_provision_inside_the_threshold_stays_quiet() -> None:
    assert not _persist(PROVISION_SLOW_THRESHOLD_SECONDS - 1).called


def test_the_threshold_is_ten_minutes() -> None:
    assert PROVISION_SLOW_THRESHOLD_SECONDS == 600
