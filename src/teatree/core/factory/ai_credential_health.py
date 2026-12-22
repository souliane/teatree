"""Operational signal for a factory with no instance AI credential it can read."""

from django.db import DatabaseError
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.credential_inventory import (
    CredentialIdle,
    CredentialState,
    InstanceCredential,
    fully_held_pools,
    instance_ai_credentials,
)


def _held_pool_signals() -> tuple[HealthSignal, ...]:
    return tuple(
        HealthSignal(
            fingerprint=f"ai-credential-pool-held:{kind.value}",
            severity="critical",
            kind="ai_credential",
            summary=(
                f"every {kind.value} credential is set aside with no reset ({'; '.join(pool)}): tasks on it stay "
                "parked until one is funded or replaced, and resume on their own"
            ),
        )
        for kind, pool in fully_held_pools(timezone.now()).items()
    )


def ai_credential_signals() -> SignalCollection:
    try:
        credentials = instance_ai_credentials()
        held = () if CredentialIdle.read(timezone.now(), credentials=credentials) is not None else _held_pool_signals()
    except DatabaseError:
        return SignalCollection(unread=("ai_credential_signals",))
    if any(credential.usable for credential in credentials):
        return SignalCollection(held)
    unreadable = sorted(c.entry for c in credentials if c.state is CredentialState.UNREADABLE)
    named = f" (unreadable: {', '.join(unreadable)})" if unreadable else ""
    return SignalCollection(
        (
            HealthSignal(
                fingerprint="ai-credential-missing",
                severity="critical",
                kind="ai_credential",
                summary=f"no usable instance-scope AI credential{named} — {InstanceCredential.remedy()}",
            ),
        )
    )
