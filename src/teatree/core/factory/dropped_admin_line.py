"""An admin's Slack line a guard keeps from waking the factory is a health signal, never a Slack notice."""

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.models.known_issue import KnownIssue
from teatree.loop.owner_identity import asker_level
from teatree.types import AskerLevel

FINGERPRINT_PREFIX = "slack-admin-line-dropped"
KIND = "slack_admin_line_dropped"


def record_dropped_admin_line(overlay: str, event: dict, guard: str) -> None:
    """One warning per dropped line of an admin, naming its channel, timestamp and the guard; others leave none."""
    user = event.get("user")
    if not isinstance(user, str) or asker_level(user, messaging_from_overlay(overlay or None)) is not AskerLevel.ADMIN:
        return
    channel, ts = str(event.get("channel") or "?"), str(event.get("ts") or "?")
    KnownIssue.objects.record_reactive(
        HealthSignal(
            fingerprint=f"{FINGERPRINT_PREFIX}:{channel}:{ts}",
            severity=KnownIssue.Severity.WARNING,
            kind=KIND,
            overlay=overlay,
            summary=(
                f"A Slack line of an admin (channel {channel}, ts {ts}) was dropped by the {guard}, "
                "so it never reached the factory."
            ),
        )
    )
