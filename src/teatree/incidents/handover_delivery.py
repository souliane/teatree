from datetime import timedelta

from django.db import DatabaseError
from django.utils import timezone

from teatree.config import handover_mirror_path
from teatree.core.factory.health_signal import HealthSignal

PARKED_TARGET = "next-session"
UNCLAIMED_AFTER = timedelta(hours=24)
_UNCLAIMED_FINGERPRINT = "factory-handover-unclaimed"
_UNREADABLE_FINGERPRINT = "factory-handover-unreadable"


def health_signals() -> list[HealthSignal]:
    from teatree.core.models import SessionHandover

    try:
        aged = SessionHandover.objects.filter(claimed_at__isnull=True, created_at__lt=timezone.now() - UNCLAIMED_AFTER)
        count = aged.count()
        oldest = aged.order_by("created_at", "pk").first()
    except DatabaseError as exc:
        return [
            HealthSignal(
                fingerprint=_UNREADABLE_FINGERPRINT,
                severity="warning",
                kind="handover",
                summary=f"the hand-off table could not be read, so unclaimed hand-offs are not being watched ({exc})",
            )
        ]
    if oldest is None:
        return []
    return [
        HealthSignal(
            fingerprint=_UNCLAIMED_FINGERPRINT,
            severity="warning",
            kind="handover",
            summary=(
                f"{count} unclaimed hand-off(s) older than {UNCLAIMED_AFTER.total_seconds() / 3600:.0f}h; "
                f"oldest is #{oldest.pk} for {oldest.to_session or PARKED_TARGET} from {oldest.created_at:%Y-%m-%d}. "
                f"Each is mirrored under {handover_mirror_path().parent}; "
                "the next session to start claims a parked one."
            ),
        )
    ]
