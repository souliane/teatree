"""The owner's notice that a checkout was quarantined, and the alarm that sends it."""

from pathlib import Path

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.notify import NotifyKind, notify_user


def quarantine_notice(record: Path, added: int) -> str:
    """The owner's notice of a quarantine: fixed text, a count and the record's path, never the checkout's own text."""
    return (
        f"A checkout's git configuration gained {added} key(s) while a contained git ran there, so the factory runs "
        f"no more git in it until `t3 doctor git-quarantine-clear` lifts it. Record: {record}"
    )


def raise_quarantine_alarm(record: Path, added: int) -> None:
    notify_user(
        quarantine_notice(record, added),
        kind=NotifyKind.INFO,
        idempotency_key=f"git-quarantine:{record.name}:{record.stat().st_mtime_ns}",
        audience=NotifyAudience.ADMIN_ESCALATION,
    )
