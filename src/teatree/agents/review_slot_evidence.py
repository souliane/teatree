"""What a review in an agent slot reads in its brief: the recorded plan, and how to treat a test it cannot run.

The slot's own `t3` has no control database, so the plan must travel in the brief; and a product test
that needs a database the slot does not have hangs instead of failing.
"""

from typing import TYPE_CHECKING, Final

from teatree.core.gates.plan_currency_gate import latest_plan_artifact
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task

if TYPE_CHECKING:
    from teatree.core.models import Task

PLAN_CAP_BYTES: Final = 12_000

SLOT_TEST_LIMIT_LINES: Final = (
    "TESTS THIS SLOT CANNOT RUN: an agent slot has no product test database, so a run that needs one hangs.",
    "Give a targeted run at most 5 minutes. When a run cannot start or finish here, stop it, add a note finding",
    'with "basis": "venue_limit" naming the command, and still return review_verdict from the diff, the plan',
    "below and the check-runs. Return review_venue_limit only when the diff itself cannot be read here:",
    '  {"limits": ["<limit>"]} without review_verdict; the factory retries elsewhere.',
)


def recorded_plan_lines(task: "Task") -> tuple[str, ...]:
    """The work ticket's latest plan, capped, or a line saying none is recorded."""
    plan = latest_plan_artifact(gated_ticket_for_review_task(task) or task.ticket)
    if plan is None or not plan.plan_text.strip():
        return ("", "RECORDED PLAN: no plan artifact is recorded for the work ticket.")
    text = plan.plan_text.strip()
    raw = text.encode()
    if len(raw) > PLAN_CAP_BYTES:
        cut = raw[:PLAN_CAP_BYTES].decode(errors="ignore")
        text = f"{cut}\n[plan truncated: {len(raw)} bytes recorded, the first {PLAN_CAP_BYTES} shown]"
    return ("", "RECORDED PLAN (the work ticket's latest plan artifact, read in the worker):", text)
