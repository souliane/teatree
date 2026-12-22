from django.db import DatabaseError

from teatree.core.factory.health_signal import HealthSignal
from teatree.ops.models.owner_ask_vocabulary import VersionStatus
from teatree.owner_asks import stall
from teatree.owner_asks.report import shown


def health_signals() -> list[HealthSignal]:
    try:
        asks = stall.unattended()
        summaries = []
        for ask in asks[:5]:
            statement = next((v.statement for v in ask.versions.all() if v.status == VersionStatus.IN_FORCE), "")
            summaries.append(f"ask:{ask.pk} x{ask.times_asked} {shown(statement)[:60]}")
    except DatabaseError:
        return [
            HealthSignal(
                fingerprint="factory-owner-asks-unreadable",
                severity="warning",
                kind="owner-ask",
                summary="the owner-ask store could not be read; unattended asks cannot be checked",
            )
        ]
    if not asks:
        return []
    return [
        HealthSignal(
            fingerprint="factory-owner-asks-unattended",
            severity="warning",
            kind="owner-ask",
            summary=f"{len(asks)} unattended ask(s): {'; '.join(summaries)}",
        )
    ]
