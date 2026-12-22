"""The loop watchdog: one wall-clock ceiling on a run."""

from teatree.agents.runner_watchdog import WATCHDOG_MAX_RUNTIME_SECONDS, LoopWatchdog


def test_a_run_inside_the_ceiling_never_breaches() -> None:
    assert LoopWatchdog(max_runtime_seconds=600).breach_reason(elapsed_seconds=60) is None


def test_a_run_past_the_ceiling_names_the_observed_runtime() -> None:
    reason = LoopWatchdog(max_runtime_seconds=30).breach_reason(elapsed_seconds=31)

    assert reason is not None
    assert "runtime" in reason
    assert "31s > 30s" in reason


def test_the_shipped_ceiling_is_a_day_above_the_work_ceiling() -> None:
    assert WATCHDOG_MAX_RUNTIME_SECONDS == 24 * 60 * 60
