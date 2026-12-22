"""Detect a periodic loop that completed a tick without a task or named reason."""

import logging
from typing import TYPE_CHECKING

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.modelkit.db_retry import skip_when_locked
from teatree.core.models.known_issue import KnownIssue

if TYPE_CHECKING:
    from teatree.loop.tick import TickReport

logger = logging.getLogger(__name__)


def silence_fingerprint(loop: str) -> str:
    """The health row a periodic loop holds open while its ticks end with neither a task nor a named reason."""
    return f"loop-silent:{loop}"


def periodic_tick_is_silent(loop: str, *, jobs_built: bool, report: "TickReport") -> bool:
    fingerprint = silence_fingerprint(loop)
    if report.errors:
        return False
    if any(signal.kind.endswith(".queued") and signal.payload.get("task_id") for signal in report.signals):
        _resolve_silence(fingerprint)
        return False
    if any(isinstance(signal.payload.get("reason"), str) and signal.payload["reason"] for signal in report.signals):
        _resolve_silence(fingerprint)
        return False
    reason = "no signal after scanner job" if jobs_built else "no scanner job was built"
    summary = f"periodic loop {loop} returned without a task or named reason: {reason}"
    with skip_when_locked(f"{fingerprint} health write"):
        KnownIssue.objects.record_reactive(
            HealthSignal(
                fingerprint=fingerprint,
                severity=KnownIssue.Severity.WARNING,
                kind="loop_silent",
                summary=summary,
            )
        )
    logger.warning("%s", summary)
    return True


def _resolve_silence(fingerprint: str) -> None:
    with skip_when_locked(f"{fingerprint} health write"):
        KnownIssue.objects.resolve_fingerprint(fingerprint)
