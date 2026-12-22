"""Loop watchdog for the executor: the wall-clock ceiling on one run."""

from dataclasses import dataclass

WATCHDOG_MAX_RUNTIME_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class LoopWatchdog:
    """Detects a stuck loop during the heartbeat loop.

    When the running task's wall-clock runtime crosses the ceiling the heartbeat loop interrupts the agent and a
    ``stuck_loop`` ``TaskAttempt`` failure is recorded with the observed runtime.
    """

    max_runtime_seconds: float

    def breach_reason(self, *, elapsed_seconds: float) -> str | None:
        """Return a reason string with the observed runtime, or ``None`` if healthy."""
        if elapsed_seconds > self.max_runtime_seconds:
            return (
                f"runtime ceiling exceeded: ran {elapsed_seconds:.0f}s "
                f"> {self.max_runtime_seconds:.0f}s without exiting"
            )
        return None
