"""Schedule planning for the tickets the plan gate refused.

A ticket at NOT_STARTED whose coding task the plan-before-dispatch gate refused for
carrying no ``PlanArtifact`` needs planning scheduled before anything else can run.
``persistence._handle_orchestrator`` schedules it at admission; this sweep covers a
ticket refused later. It selects off the failure's NAME rather than its text:
``FailureKind.PLAN_MISSING`` is precisely what the refusal is, and classifying it is what
lets a recovery mechanism see it. Once routed the ticket is WORK_STARTED, so the existing
``stuck_ticket_redispatch`` sweep owns it from there — including its repair budget and
its loud escalation — and this module needs neither.

The candidate set is deliberately narrow. ``core.intake.fix_first.AUTHOR_STATE_PHASE``
excludes the early states, and widening IT would be the cheaper-looking fix: it would
also hand a planning task to each per-overlay cadence placeholder ticket
(``scanning-news://``, ``eval-local://``, …), which sits at NOT_STARTED by design and has
no planning to do. Evidence of a refused implementing dispatch is what separates a
stranded ticket from a placeholder, so that evidence is the predicate.

Lives in ``teatree.loop`` (orchestration): it composes a ``core`` FSM method with a
``core.models`` predicate over a housekeeping sweep, exactly as its sibling does.
"""

import logging

from teatree.core.managers_task_claim import redispatch_window
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, Ticket
from teatree.core.models.plan_decision import has_plan_decision
from teatree.core.models.row_plan_store import row_plan_verdict
from teatree.core.models.ticket_start_record import start_refusal

logger = logging.getLogger(__name__)

#: The states a ticket the plan gate refused is stranded in. Its intake never advanced it,
#: so it never reached the WORK_STARTED rung ``stuck_ticket_redispatch`` picks tickets up at.
_STRANDED_STATES: tuple[str, ...] = (Ticket.State.NOT_STARTED, Ticket.State.SCOPED)


def redispatch_unplanned_tickets() -> int:
    """Route each plan-gate-stranded ticket onto the planning path. Returns the count routed."""
    routed = 0
    for ticket in _stranded_candidates():
        if start_refusal(ticket, phase="planning") is not None:
            continue
        # Per-item fault isolation: one poison row must not strand every other.
        try:
            with redispatch_window() as refusal:
                if refusal:
                    continue
                ticket.begin_planning()
        except Exception:
            logger.exception("Unplanned-ticket redispatch skipped ticket %s", ticket.pk)
            continue
        logger.info("Ticket %s routed to planning after a plan_missing refusal", ticket.pk)
        routed += 1
    return routed


def _stranded_candidates() -> list[Ticket]:
    """Early-state author tickets whose last implementing dispatch was refused for a missing plan.

    Three narrowings, each load-bearing. Nothing in flight, so a ticket already being
    worked is left alone. A FAILED task carrying ``PLAN_MISSING``, which is the evidence
    a placeholder ticket can never have. And a LIVE re-read of the gate, so a ticket
    planned by hand since the refusal — or one carrying a ``skip-planning`` marker — is
    not dragged back through a phase it no longer needs. A row whose own store decides its
    plan is never planned here: the store, not a planning task, is what releases it.
    """
    stranded = (
        Ticket.objects.filter(role=Ticket.Role.AUTHOR, state__in=_STRANDED_STATES)
        .filter(tasks__status=Task.Status.FAILED, tasks__failure_kind=FailureKind.PLAN_MISSING)
        .exclude(tasks__status__in=Task.Status.active())
        .distinct()
    )
    return [t for t in stranded if row_plan_verdict(t) is None and not has_plan_decision(t)]
