"""``ticket show`` / ``expedite`` / ``dead-rows`` — read or set a ticket's state.

Split out of ``ticket.py`` as a :class:`TicketShowCommands` mixin (the same MRO
split as ``RubricCommands``) so the already-cap-bound command god-module does not
grow. Holds ``show`` (per-phase ``attempt N/max`` budget over the ticket's
``TaskAttempt`` rows), ``expedite`` (the release-blocker flag), and ``dead-rows``
(the rows no forge query can reach).
"""

from typing import IO, Annotated, NotRequired, TypedDict, cast

import typer
from django_typer.management import TyperCommand, command

from teatree.core.intake.interactive_operator import acting_operator
from teatree.core.issue_writes.due_date_write import ExpediteRefusedError, expedite
from teatree.core.machine_output import emit
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import TaskAttempt, Ticket
from teatree.core.models.attempt_cap_lift import admin_lifts
from teatree.core.models.task_repair_queries import repair_iterations
from teatree.core.repair_loop import max_phase_iterations


class PhaseBudgetRow(TypedDict):
    phase: str
    attempts: int
    max: int
    lifts: NotRequired[list[str]]


class TicketShowResult(TypedDict):
    ticket_id: int
    state: str
    overlay: str
    issue_url: str
    expedited: bool
    phases: list[PhaseBudgetRow]
    merge_voids: NotRequired[list[str]]


class DeadRowResult(TypedDict):
    ticket_id: int
    state: str
    overlay: str
    held_text: str


class ExpediteResult(TypedDict, total=False):
    ticket_id: int
    expedited: bool


def phase_budget_rows(ticket: Ticket) -> list[PhaseBudgetRow]:
    """Per-phase ``(attempts, max)`` budget for *ticket*, ordered by first attempt.

    Attempts are grouped by the canonical phase token so a short-verb ``review``
    and gerund ``reviewing`` collapse into one row, matching how the repair-loop
    counts a ticket-phase. ``max`` is the configured iteration cap. Scheduling-event
    attempts (limit-parks, recoverable-exhaustion dips) are EXCLUDED so the displayed
    count matches the budget query ``task_repair_queries.phase_attempts`` — a usage-window park
    is not a work iteration, so counting it inflated ``attempt N/max`` past the cap.
    """
    counts: dict[str, int] = {}
    first_pk: dict[str, int] = {}
    attempts = TaskAttempt.objects.filter(task__ticket_id=ticket.pk).select_related("task")
    for attempt in repair_iterations(attempts):
        phase = normalize_phase(attempt.task.phase) or "(none)"
        counts[phase] = counts.get(phase, 0) + 1
        first_pk.setdefault(phase, attempt.pk)
    rows = [
        PhaseBudgetRow(phase=phase, attempts=counts[phase], max=max_phase_iterations(ticket, phase))
        for phase in sorted(counts, key=lambda p: first_pk[p])
    ]
    for row in rows:
        if lifts := admin_lifts(ticket, row["phase"]):
            row["lifts"] = [
                f"lifted to {lift.ceiling} by {lift.admin} at {lift.at} (card #{lift.card})" for lift in lifts
            ]
    return rows


def render_ticket_show(result: TicketShowResult) -> str:
    """Render a terse human-readable ``ticket show`` block from *result*."""
    lines = [
        f"Ticket #{result['ticket_id']} [{result['state']}]",
        f"  overlay: {result['overlay'] or '-'}",
        f"  issue:   {result['issue_url'] or '-'}",
    ]
    lines.extend(f"  {void}" for void in result.get("merge_voids", []))
    if not result["phases"]:
        lines.append("  phases:  (no attempts yet)")
        return "\n".join(lines)
    lines.append("  phases:")
    for row in result["phases"]:
        lines.append(f"    {row['phase']}: attempt {row['attempts']}/{row['max']}")
        lines.extend(f"      {lift}" for lift in row.get("lifts", []))
    return "\n".join(lines)


def _render_dead_rows(rows: list[DeadRowResult]) -> str:
    if not rows:
        return "  no unfindable ticket rows\n"
    return "".join(f"  ticket {row['ticket_id']} ({row['state']}): {row['held_text']}\n" for row in rows)


class TicketShowCommands(TyperCommand):
    """The ``ticket show`` command, mounted via MRO inheritance.

    Lives here as a mixin the ``ticket`` command inherits (the same split as
    ``RubricCommands``) so its LOC stays out of the already-cap-bound
    ``ticket.py``. django-typer collects ``@command`` methods from every
    ``TyperCommand`` base in the MRO, so the CLI surface is unchanged.
    """

    @command()
    def show(self, ticket_id: int) -> TicketShowResult:
        """Show a ticket's state plus the per-phase ``attempt N/max`` budget.

        Surfaces the visible repair-loop iteration budget: for each phase the
        ticket has attempted, ``attempt <count>/<cap>`` against the configurable
        ``MAX_PHASE_ITERATIONS`` cap, so the operator can see how much of the
        retry budget each phase has burned before the re-queue chokepoint refuses
        with ``MaxIterationsExceeded``.
        """
        try:
            ticket = Ticket.objects.get(pk=ticket_id)
        except Ticket.DoesNotExist:
            self.stderr.write(f"  Ticket {ticket_id} not found")
            raise SystemExit(1) from None
        result: TicketShowResult = {
            "ticket_id": int(ticket.pk),
            "state": ticket.state,
            "overlay": ticket.overlay,
            "issue_url": ticket.issue_url,
            "expedited": ticket.due_now,
            "phases": phase_budget_rows(ticket),
            "merge_voids": [void.describe() for void in ticket.merge_voids.all()],
        }
        self.stdout.write(render_ticket_show(result))
        return result

    @command(name="dead-rows")
    def dead_rows(
        self,
        *,
        json_output: Annotated[bool, typer.Option("--json", help="Emit the rows as JSON.")] = False,
    ) -> list[DeadRowResult]:
        """List every non-terminal ticket intake can never find, oldest lane first.

        The enumeration behind the doctor's dead-ticket WARN, which names only the
        first few. Read-only: each row records a request someone was told is tracked,
        so whether to re-file it or let it go is the operator's call, never this
        command's.
        """
        rows: list[DeadRowResult] = [
            {
                "ticket_id": int(ticket.pk),
                "state": ticket.state,
                "overlay": ticket.overlay,
                "held_text": ticket.recorded_request(),
            }
            for ticket in Ticket.objects.unfindable()
        ]
        self.print_result = False
        emit(
            rows,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=_render_dead_rows(rows),
        )
        return rows

    @command()
    def expedite(
        self,
        ticket_id: int,
        *,
        off: Annotated[bool, typer.Option("--off", help="Take today's due date off instead of writing it.")] = False,
    ) -> ExpediteResult:
        """Expedite a ticket by writing today as its issue's due date (``--off`` takes it off).

        Its tasks rank at admission right after the fixes of the factory's own merge requests, and it shows as a ⚡
        statusline chip; the due date relaxes no gate. Each change records the new state, who ran it, its source and
        the time in the ticket's ``priority_changes`` history; only an active admin's expedite overrules a not-wanted
        verdict or a close hold and makes the pending-checks merge waiver issuable. Repeating the same request leaves
        the history unchanged.
        """
        try:
            ticket = Ticket.objects.get(pk=ticket_id)
        except Ticket.DoesNotExist:
            self.stderr.write(f"  Ticket {ticket_id} not found")
            raise SystemExit(1) from None
        try:
            expedited = expedite(ticket, enabled=not off, source="cli", by=acting_operator())
        except ExpediteRefusedError as refusal:
            self.stderr.write(f"  Ticket {ticket_id} not changed: {refusal}")
            raise SystemExit(1) from None
        self.stdout.write(f"  {'expedited' if expedited else 'cleared expedite on'} ticket {ticket.pk}")
        return {"ticket_id": int(ticket.pk), "expedited": expedited}
