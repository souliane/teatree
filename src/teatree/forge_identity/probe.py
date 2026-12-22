from teatree.box_probe.box_probe_rows import Row, State
from teatree.forge_identity.agreements import exception_status


def identity_exceptions_row() -> Row:
    records, problem = exception_status()
    detail = "; ".join(f"{record.repo}: {', '.join(sorted(record.actions))} until {record.until}" for record in records)
    return Row(
        "identity-exceptions",
        State.WARN if records or problem else State.OK,
        problem or detail or "no active user identity exceptions",
    )
