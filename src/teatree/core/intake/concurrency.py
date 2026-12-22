"""Intake's own budget of open tickets; measured admission alone decides when each of their tasks starts."""

#: The seat count a busy box grants; one ticket holds a slot per task it has queued.
INTAKE_TICKET_BUDGET = 10


def resolve_intake_concurrency() -> int:
    return INTAKE_TICKET_BUDGET
