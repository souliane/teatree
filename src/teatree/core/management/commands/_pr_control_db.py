"""``pr`` control-DB reachability concern (split out of ``pr.py``).

Every ``pr`` path past its own preconditions needs the ORM, so a process that cannot open the
control database is refused with the cause and the remedy, not a raw ``OperationalError``.
"""

from typing import TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, connection

from teatree.core.factory.report import ReportKind, clear, report


class ControlDbUnreachableError(TypedDict):
    """``pr create`` refused before touching the ORM because the control DB is out of reach."""

    error: str
    hint: str


def unreachable_control_db_reason() -> str | None:
    """Why this process cannot open the control database, or ``None`` when it can."""
    try:
        connection.ensure_connection()
    except (ImproperlyConfigured, DatabaseError) as failed:
        report(ReportKind.CONTROL_DB_UNREACHABLE)
        return f"{failed.__class__.__name__}: {failed}"
    clear(ReportKind.CONTROL_DB_UNREACHABLE)
    return None


def control_db_unreachable_error(reason: str) -> ControlDbUnreachableError:
    """The ``pr create`` refusal for an unreachable control DB — a remedy, not a diagnosis.

    Worded so it cannot be mistaken for the OTHER refusal this command produces: a
    missing ``Ticket`` row is a state fact with a state remedy, while this is a
    reachability fact whose only remedy is running the command where the control database is configured.
    """
    return ControlDbUnreachableError(
        error=(
            f"`pr create` cannot open the control DB: {reason}. Re-run this where the control database is "
            f"configured — never fall back to a raw `gh pr create`, which bypasses the ship gates, the FSM "
            f"transition and the on-behalf gates."
        ),
        hint="t3 <overlay> pr create <ticket-id> in the worker container",
    )
