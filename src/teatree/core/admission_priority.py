"""The admission score shared by both headless chokepoints, loop claims and task-list inspection.

Waiting tasks are admitted in this order: the owner's own message; then loop-lane work (it is counted by no seat
bound, so this order only ranks it among its own and for a one-row claim; a review of the owner's or the factory's own
merge request ranks behind the other loop-lane work); then the fix of one of the factory's own
merge requests (a debugging task: the merge request holds finished work back until it is fixed); then
expedited work; then started work. Assigned board order and issue due date rank new work before the score; a merge
request takes the earliest due date of the tickets it was shipped for, which ranks started work of equal score.
The first planning of a ticket an admin started by hand or asked for in a message counts as started and ranks ahead
of coding.
The score is one sum of named parts per task, highest first; among equal scores the requester holding the fewest
expensive seats goes first (:mod:`teatree.core.admission.fair_claim`); then a started
pull request's earliest current admission breaks ties before the older task row. Every caller orders through
:data:`ADMISSION_ORDER`, so a new part is added here without touching any of them.
"""

from datetime import timedelta
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db import models
from django.db.models import Case, Exists, ExpressionWrapper, F, IntegerField, OuterRef, Q, Value, When
from django.db.models.expressions import BaseExpression, OrderBy
from django.utils import timezone

from teatree.core.admission.fair_claim import requester_load_part
from teatree.core.intake.queue_order import DueDate, waiting_board_order
from teatree.core.managers_admission import SeatedApart, lane_membership_q, loop_lane_q, own_review_q
from teatree.core.managers_task_claim import ClaimOrder
from teatree.core.modelkit.due_date import due_now_rank
from teatree.core.modelkit.loop_runs import periodic_loop_q
from teatree.core.modelkit.phases import PhaseCost, cheap_phase_spellings, phase_spellings

if TYPE_CHECKING:
    from teatree.core.models.plan_artifact import PlanArtifact
    from teatree.core.models.pull_request import PullRequest

ADMISSION_OWNER_ALIAS = "_admission_owner"
ADMISSION_LOOP_ALIAS = "_admission_loop"
ADMISSION_OWN_FIX_ALIAS = "_admission_own_fix"
ADMISSION_EXPEDITED_ALIAS = "_admission_expedited"
ADMISSION_SCORE_ALIAS = "_admission_score"
ADMISSION_PRIORITY_ALIAS = "_admission_priority"
ADMISSION_STAGE_ALIAS = "_admission_stage"
PR_STARTED_ALIAS = "_pr_started_at"
ADMISSION_STARTED_ALIAS = "_admission_started"
ADMISSION_REQUESTER_LOAD_ALIAS = "_admission_requester_load"
ADMISSION_ORDER: tuple[str | OrderBy, ...] = (
    f"-{ADMISSION_OWNER_ALIAS}",
    f"-{ADMISSION_LOOP_ALIAS}",
    f"-{ADMISSION_OWN_FIX_ALIAS}",
    f"-{ADMISSION_EXPEDITED_ALIAS}",
    f"-{ADMISSION_STARTED_ALIAS}",
    *waiting_board_order(Q(**{ADMISSION_STARTED_ALIAS: 0, f"{ADMISSION_PRIORITY_ALIAS}__gte": 0})),
    f"-{ADMISSION_SCORE_ALIAS}",
    F(ADMISSION_REQUESTER_LOAD_ALIAS).asc(),
    DueDate.among_equals(),
    F(PR_STARTED_ALIAS).asc(nulls_last=True),
    "pk",
)

#: Stage part: review lane, started pull request, a periodic task that waited (a loop-lane one passes a review),
#: continuing work, then a new ticket.
_REVIEW_STAGE = 600
_STARTED_REVIEW_STAGE = 900
_STARTED_PR_STAGE = 350
_ORDERED_PLANNING_STAGE = 400
_CONTINUING_STAGE = 100
_AGED_PLANNING_STAGE = 150
_AGED_PERIODIC_STAGE = 250
_AGED_LOOP_STAGE = 650
_NEW_TICKET_STAGE = 0
_PLANNING_AGE_WINDOW = timedelta(hours=24)
_PERIODIC_AGE_WINDOW = timedelta(hours=12)
#: Priority part: expedited adds 200 points; started pull requests and reviews retain higher stages.
_EXPEDITED_PRIORITY = 200
_NIT_PRIORITY = -1000
ADMISSION_ORDER_TEXT = (
    "admin messages first, then loop-lane work, own merge request fixes, expedited, "
    f"started work, assigned board order, earliest due date; expedited +{_EXPEDITED_PRIORITY}, stage, age; "
    "among equal scores a merge request's earliest due date"
)


def _starting_states_q() -> Q:
    from teatree.core.models import Ticket  # FSM state is the fact the rank needs

    return Q(ticket__state__in=(Ticket.State.NOT_STARTED, Ticket.State.SCOPED, Ticket.State.WORK_STARTED))


def _planned_q() -> Q:
    plan_artifact = cast("type[PlanArtifact]", apps.get_model("core", "PlanArtifact"))
    return Q(Exists(plan_artifact.objects.filter(ticket_id=OuterRef("ticket_id"))))


def _initial_phase_q() -> Q:
    """A parentless initial phase on a ticket in one of its starting states."""
    autostart_phases = phase_spellings("planning") + phase_spellings("scoping")
    return Q(parent_task__isnull=True) & Q(phase__in=autostart_phases) & _starting_states_q()


def _new_ticket_autostart_q() -> Q:
    """An initial phase on a ticket with no recorded plan; a ticket sent back to its start keeps the plan it had."""
    return _initial_phase_q() & ~_planned_q()


def _ordered_planning_q() -> Q:
    """An initial phase of a ticket an admin started from a terminal or asked for in a message."""
    from teatree.core.models.ticket_start_record import APPROVAL_KEY, StartSource

    ordered = (str(StartSource.TERMINAL), str(StartSource.ADMIN_MESSAGE))
    return _initial_phase_q() & Q(**{f"ticket__extra__{APPROVAL_KEY}__source__in": ordered})


def _aged_periodic_q() -> Q:
    return periodic_loop_q() & Q(created_at__lte=timezone.now() - _PERIODIC_AGE_WINDOW)


def _priority_part() -> Case:
    """P, the ticket's priority: a nit follow-up sinks, an expedited ticket (its due date has come) rises."""
    return Case(
        When(ticket__extra__nit_follow_up=True, then=Value(_NIT_PRIORITY)),
        When(**{ADMISSION_EXPEDITED_ALIAS: 1}, then=Value(_EXPEDITED_PRIORITY)),
        default=Value(0),
        output_field=IntegerField(),
    )


def _owner_part() -> Case:
    """The owner's own Slack message outranks every other waiting task, expedited ones included."""
    return Case(
        When(SeatedApart.coordinating(), then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    )


def _loop_part() -> Case:
    """Loop-lane work outranks the rest: it never competes for the shared bound."""
    return Case(
        When(own_review_q(), then=Value(1)),
        When(loop_lane_q(), then=Value(2)),
        default=Value(0),
        output_field=IntegerField(),
    )


def _own_mr_fix_q(has_live_pr: Exists) -> Q:
    """A debugging task on a ticket with an open merge request, or keyed on a merge request with a fix on record."""
    fix_attempt = apps.get_model("core", "RedMrFixAttempt")
    keyed_on_fixed_mr = Exists(fix_attempt.objects.filter(pr_url=OuterRef("ticket__issue_url")))
    return Q(phase__in=phase_spellings("debugging")) & (Q(has_live_pr) | Q(keyed_on_fixed_mr))


def _own_fix_part(has_live_pr: Exists) -> Case:
    """The fix of an own merge request outranks the rest."""
    return Case(When(_own_mr_fix_q(has_live_pr), then=Value(1)), default=Value(0), output_field=IntegerField())


def _stage_part(has_live_pr: Exists) -> Case:
    return Case(
        When(loop_lane_q() & _aged_periodic_q(), then=Value(_AGED_LOOP_STAGE)),
        When(Q(phase__in=cheap_phase_spellings()) & has_live_pr, then=Value(_STARTED_REVIEW_STAGE)),
        When(phase__in=cheap_phase_spellings(), then=Value(_REVIEW_STAGE)),
        When(_ordered_planning_q(), then=Value(_ORDERED_PLANNING_STAGE)),
        When(has_live_pr, then=Value(_STARTED_PR_STAGE)),
        When(
            _initial_phase_q() & Q(created_at__lte=timezone.now() - _PLANNING_AGE_WINDOW),
            then=Value(_AGED_PLANNING_STAGE),
        ),
        When(_aged_periodic_q(), then=Value(_AGED_PERIODIC_STAGE)),
        When(_new_ticket_autostart_q(), then=Value(_NEW_TICKET_STAGE)),
        default=Value(_CONTINUING_STAGE),
        output_field=IntegerField(),
    )


def _live_prs() -> "models.QuerySet[PullRequest]":
    pull_request = cast("type[PullRequest]", apps.get_model("core", "PullRequest"))
    return pull_request.objects.live().filter(ticket_id=OuterRef("ticket_id"))


def started_ticket_q(has_live_pr: Exists | None = None) -> Q:
    """Whether a task's ticket has started: past its plan, with one recorded, or with a live pull request."""
    return ~_starting_states_q() | _planned_q() | Q(Exists(_live_prs()) if has_live_pr is None else has_live_pr)


def _started_part(has_live_pr: Exists) -> Case:
    """1 once the ticket has started; a nit follow-up keeps its rank.

    Only development work waits behind started work: a non-expensive lane (review, maintenance) keeps its score order.
    """
    begun = started_ticket_q(has_live_pr) | ~lane_membership_q(PhaseCost.EXPENSIVE) | _ordered_planning_q()
    return Case(
        When(Q(ticket__extra__nit_follow_up=True), then=Value(0)),
        When(begun, then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    )


def admission_priority_annotations(*, occupied: Q | None = None) -> dict[str, BaseExpression]:
    live_prs = _live_prs()
    has_live_pr = Exists(live_prs)
    return {
        ADMISSION_OWNER_ALIAS: _owner_part(),
        ADMISSION_LOOP_ALIAS: _loop_part(),
        ADMISSION_OWN_FIX_ALIAS: _own_fix_part(has_live_pr),
        ADMISSION_EXPEDITED_ALIAS: due_now_rank("ticket__"),
        ADMISSION_STARTED_ALIAS: _started_part(has_live_pr),
        ADMISSION_REQUESTER_LOAD_ALIAS: requester_load_part(occupied=occupied),
        ADMISSION_PRIORITY_ALIAS: _priority_part(),
        ADMISSION_STAGE_ALIAS: _stage_part(has_live_pr),
        ADMISSION_SCORE_ALIAS: ExpressionWrapper(
            F(ADMISSION_PRIORITY_ALIAS) + F(ADMISSION_STAGE_ALIAS), output_field=IntegerField()
        ),
        PR_STARTED_ALIAS: models.Subquery(
            live_prs.with_flow_stamps().order_by("flow_started_at", "pk").values("flow_started_at")[:1]
        ),
        **DueDate.of_tasks(),
    }


def admission_claim_order(*, occupied: Q | None = None) -> ClaimOrder:
    return ClaimOrder(annotations=admission_priority_annotations(occupied=occupied), order_by=ADMISSION_ORDER)


__all__ = [
    "ADMISSION_EXPEDITED_ALIAS",
    "ADMISSION_LOOP_ALIAS",
    "ADMISSION_ORDER",
    "ADMISSION_ORDER_TEXT",
    "ADMISSION_OWNER_ALIAS",
    "ADMISSION_OWN_FIX_ALIAS",
    "ADMISSION_PRIORITY_ALIAS",
    "ADMISSION_REQUESTER_LOAD_ALIAS",
    "ADMISSION_SCORE_ALIAS",
    "ADMISSION_STAGE_ALIAS",
    "ADMISSION_STARTED_ALIAS",
    "admission_claim_order",
    "admission_priority_annotations",
    "started_ticket_q",
]
