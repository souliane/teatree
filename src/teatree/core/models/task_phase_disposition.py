"""FSM phase-transition disposition + wedge escalation for completed phase tasks.

Split out of ``task.py`` (the Task-model lifecycle module): these helpers decide
a completed phase task's FSM disposition — derive a transition's declared source
states, hold an unshippable SELF_REVIEWED ticket, and escalate a genuine FSM
wedge as a durable ``DeferredQuestion``. None of it is core Task lifecycle
(claim / lease / complete / route), so it lives in its own concern module.
"""

import logging
import re
from typing import TYPE_CHECKING, cast

from django.db.models import Max, Q
from django_fsm import can_proceed

from teatree.core.modelkit.e2e_lane import SPEC_TARGETS, counting_targets, own_build_on, target_flag
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import HEAD_SUPERSEDED_PREFIX, unparked
from teatree.core.models.coding_route import CODING_STATES, coding_route
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.plan_decision import has_plan_decision
from teatree.core.models.review_checkout import (
    GATE_REVIEW_REASON_PREFIX,
    pre_open_head,
    pull_request_owing_review,
    review_checkout,
)
from teatree.core.models.review_target import recorded_review_outcome, review_target_for_task
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.self_review import SelfReview, queue_review_of
from teatree.core.models.self_review_blocks import (
    ask_about_the_unmoved_head,
    may_retest_the_moved_head,
    moved_head,
    round_ended_unexplained,
)
from teatree.core.models.shippable_work import shipping_checkout, worktree_bearings
from teatree.core.models.shipping_hold import hold_unshippable_review
from teatree.core.models.task_checkout import task_review_repo
from teatree.core.models.task_lineage import review_rework_lineage, review_rework_tasks
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_checkouts import CheckoutHeadReader, missing_coding_checkout
from teatree.core.models.ticket_e2e_heads import is_current_head
from teatree.core.models.ticket_e2e_route import E2eOutcome, e2e_finding
from teatree.core.models.ticket_status import standing_ship_refusal
from teatree.core.repair_loop import max_phase_iterations, terminal_reason_fingerprint

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from teatree.core.models.task import Task
    from teatree.core.models.types import TicketExtra

logger = logging.getLogger(__name__)

_CAP_QUESTION_FINDINGS_BUDGET = 8_000
#: Repair tasks a red e2e run gets before the ticket stops on the wedge question.
RED_E2E_REPAIRS = 1
_RED_REPAIR_PREFIX = "E2e repair:"
#: The dedupe marker one wedge records under: ``source`` is the completed task's pk, or ``r`` + the
#: refusal's fingerprint for a sessionless refusal (``execute_retrospect``), one row per distinct refusal.
PHASE_WEDGE_MARKER = "fsm-wedge:{ticket}:{phase}:{source}"
#: Also matches the earlier ``tool_use_id`` key, which had no source part.
PHASE_WEDGE_MARKER_RE = re.compile(
    r"^fsm-wedge:(?P<ticket>\d+):(?P<phase>[a-z0-9_]+)(?::(?P<source>\d+|r[0-9a-f]{12}))?$"
)

#: The lifecycle-FSM target state each phase's completion should reach. A
#: completed phase task whose ticket sits BEHIND its target with no matching
#: guard is a genuine wedge (escalate); at-or-past is an idempotent replay
#: (no-op). A phase absent here is free-form work with no FSM transition.
_PHASE_TARGET_STATE: dict[str, str] = {
    "scoping": Ticket.State.WORK_STARTED,
    "planning": Ticket.State.PLAN_RECORDED,
    "coding": Ticket.State.CODED,
    "testing": Ticket.State.TESTED,
    "reviewing": Ticket.State.SELF_REVIEWED,
    "shipping": Ticket.State.PR_OPENED,
}
#: The states a completed task of each phase can move its ticket or queue work from; in any other it moves nothing.
PHASE_ACTING_STATES: dict[str, frozenset[str]] = {
    "scoping": frozenset({Ticket.State.NOT_STARTED, Ticket.State.SCOPED}),
    "planning": frozenset(Ticket.State.values) - Ticket.merged_states() - Ticket.off_ladder_states(),
    "coding": CODING_STATES,
    "testing": Ticket.transition_sources("test"),
    "e2e": frozenset({Ticket.State.TESTED}),
    "e2e_reviewing": frozenset({Ticket.State.TESTED}),
    "reviewing": frozenset({Ticket.State.TESTED, Ticket.State.SELF_REVIEWED}),
    "shipping": frozenset({Ticket.State.SELF_REVIEWED}),
}


def transition_source_states(name: str) -> set[str]:
    """The declared source states of the Ticket FSM transition *name* (derived, not hand-listed).

    Reads the ``@transition(source=[…])`` declaration straight off the FSM field
    so a branch guard can never drift from the transition it mirrors (the
    hand-duplication class). A ``source="*"`` wildcard is excluded — it carries
    no specific source to mirror.
    """
    return set(Ticket.transition_sources(name))


def _complete_reviewer_task_transition(task: "Task", ticket: Ticket) -> bool:
    """Distinguish a recorded no-review disposition from an actual review."""
    if task.review_skipped():
        if ticket.state == Ticket.State.REVIEW_DELIVERED:
            return False
        # A self-authored stray can share its reviewer ticket with an armed
        # cold review or a claimed run. mark_review_no_action consumes both.
        protected_sibling = (
            type(task)
            .objects.pending_in_phase("reviewing")
            .filter(ticket=ticket)
            .filter(Q(status=type(task).Status.CLAIMED) | Q(auto_review_dispatches__isnull=False))
            .exclude(pk=task.pk)
            .exists()
        )
        if protected_sibling:
            return False
        if can_proceed(ticket.mark_review_no_action):
            ticket.mark_review_no_action()
    else:
        recorded = recorded_review_outcome(task)
        last_attempt = task.attempts.effective().order_by("-pk").first()
        returned = (last_attempt.result or {}).get("review_verdict") if last_attempt else None
        if (recorded is not None and recorded.is_unrecorded_attempt()) or (
            recorded is None
            and isinstance(returned, dict)
            and returned.get("verdict") == ReviewVerdict.Verdict.UNVERIFIED
        ):
            return False
        ticket.mark_reviewed_externally()
    return True


def dispose_unshippable_review(ticket: Ticket) -> None:
    """Hold a no-diff review until workspace and forge evidence can settle it."""
    if ticket.state != Ticket.State.SELF_REVIEWED:
        return
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    if not extra.get("shipping_skipped"):
        return
    hold_unshippable_review(ticket)


def advance_coded_ticket(task: "Task", ticket: Ticket) -> bool:
    """Fire a completed coding task's transition, or escalate a wedge; ``True`` iff one fired.

    A held review's rework includes its coding continuations. Other coding runs queue the
    review's own rework while the held head is still current.
    """
    if not get_resolver("parts_ready_to_advance")(task, ticket):
        return False
    if ticket.state in PHASE_ACTING_STATES["coding"] or missing_coding_checkout(ticket):
        get_resolver("adopt_named_checkouts")(ticket)
    route = coding_route(ticket)
    if route == "code":
        ticket.code(parent_task=task, schedule_followup=task.mints_next_phase())
    elif route == "code_direct":
        # A plan recorded off the WORK_STARTED rung (``ticket plan`` / ``skip-planning`` on an
        # early ticket) legitimately mints coding before PLAN_RECORDED; ``code_direct`` advances it.
        ticket.code_direct(parent_task=task, schedule_followup=task.mints_next_phase())
    elif route == "address_self_review" and (held := SelfReview.open_hold_for(ticket)):
        rework = review_rework_lineage(task)
        if rework is not None and rework.review.pk == held.task_pk:
            if round_ended_unexplained(ticket, held, task):
                ask_about_the_unmoved_head(task, first_round=rework.first_round, review=held)
                return False
        elif not moved_head(ticket, held):
            queue_self_review_rework(ticket, held, after=task)
            return False
        ticket.address_self_review(parent_task=task, schedule_followup=task.mints_next_phase())
    elif can_proceed(ticket.retest_after_new_head):
        ticket.retest_after_new_head(parent_task=task)
    else:
        escalate_unmatched_phase_transition(task, phase="coding", ticket=ticket)
        return False
    ticket.save()
    return True


def advance_self_reviewed_ticket(task: "Task", ticket: Ticket) -> bool:
    """Advance a TESTED ticket on its completed self-review, unless that review held.

    A review the pre-open gate queued for a SELF_REVIEWED ticket re-drives its shipping once it passes;
    the ship re-checks the exact head, so a checkout this process cannot read never strands the ticket.
    A HOLD from that review queues its rework like any other HOLD, under the same lap bound.
    """
    if ticket.state not in PHASE_ACTING_STATES["reviewing"]:
        if GATE_REVIEW_REASON_PREFIX in task.execution_reason:
            # A review queued for one head of an owed or open MR, wherever the ticket stands (a ticketless
            # branch's own ticket never leaves its first state): no transition is due, and its note is posted
            # now, since a review that ends after the last delayed look would otherwise never reach the MR.
            _post_the_note_this_review_owes(ticket)
            return False
        escalate_unmatched_phase_transition(task, phase="reviewing", ticket=ticket)
        return False
    review = SelfReview.of_task(task)
    if (
        ticket.role == Ticket.Role.AUTHOR
        and review is not None
        and review.passed
        and review_target_for_task(task) is None
        and (
            refusal := pre_open_head(
                ticket, review.reviewed_sha, task=task, heads=dict(review.reviewed_heads), recorded=True
            ).refusal
        )
    ):
        record_stuck_transition_question(task, phase="reviewing", ticket=ticket, refusal=refusal)
        return False
    if ticket.state == Ticket.State.SELF_REVIEWED:
        return _re_drive_self_reviewed_ticket(task, ticket, review)
    if _rework_held_review(task, ticket, review) or _review_the_next_merge_request(task, ticket):
        return False
    ticket.review(parent_task=task, schedule_followup=task.mints_next_phase())
    ticket.save()
    dispose_unshippable_review(ticket)
    return True


def _review_the_next_merge_request(task: "Task", ticket: Ticket) -> bool:
    """Whether another of the ticket's merge requests still owes its review, which is then queued."""
    if (owed := pull_request_owing_review(ticket)) is None:
        return False
    if task.mints_next_phase():
        queued = queue_review_of(ticket, owed.head, owed.repo)
        logger.log(queued.log_level, "Ticket %s: %s", ticket.pk, queued.message)
    return True


def _post_the_note_this_review_owes(ticket: Ticket) -> None:
    get_resolver("publish_once_committed")(int(ticket.pk))


def _re_drive_self_reviewed_ticket(task: "Task", ticket: Ticket, review: SelfReview | None) -> bool:
    if task.recorded_by_hand() or _rework_held_review(task, ticket, review) or review is None:
        return False
    try:
        ticket.schedule_shipping(parent_task=task)
    except InvalidTransitionError as exc:
        logger.info("Ticket %s passed its self-review but shipping was not queued: %s", ticket.pk, exc)
        return False
    return True


def _rework_held_review(task: "Task", ticket: Ticket, review: SelfReview | None) -> bool:
    """Whether *task* did not pass; an agent's queues its rework, a re-test of a moved head, or a second review."""
    if review is None or review.passed:
        return False
    if not task.recorded_by_hand():
        if not review.requires_new_head:
            SelfReview.owed_at_checkout(ticket, review_checkout(ticket, task, repo=task_review_repo(task)))
        elif live := moved_head(ticket, review):
            _retest_superseded_hold(ticket, review, after=task, live=live)
        else:
            queue_self_review_rework(ticket, review)
    return True


def advance_shipped_ticket(task: "Task", ticket: Ticket) -> bool:
    """Ship a SELF_REVIEWED ticket on its completed shipping task, through the same gates as ``pr create``.

    The task-based completion path enforces the visited-phases gate
    ``_check_shipping_gate`` runs, so a SELF_REVIEWED ticket with missing testing/reviewing
    attestations cannot reach PR_OPENED through the task path. ``check_gate_across_ticket``
    raises ``QualityGateError`` when phases are missing, which propagates to the caller. A
    self-review HOLD the ticket was parked past stops it too, and queues that HOLD's rework.

    A head the ship checks refused ships only once they pass it, a person waives what refused, or it moves: the run
    that was refused may complete, the ticket stays, and what it waits for is an owner card or the wedge question.
    """
    if ticket.state not in PHASE_ACTING_STATES["shipping"]:
        escalate_unmatched_phase_transition(task, phase="shipping", ticket=ticket)
        return False
    if (held := SelfReview.open_hold_for(ticket)) is not None:
        if live := moved_head(ticket, held):
            _retest_superseded_hold(ticket, held, after=task, live=live)
        else:
            queue_self_review_rework(ticket, held, after=task)
        return False
    task.session.check_gate_across_ticket("shipping")
    checkout = shipping_checkout(ticket)
    if owed := SelfReview.owed_at_checkout(ticket, checkout):
        logger.info("Ticket %s not shipped: %s", ticket.pk, owed)
        return False
    if refused := standing_ship_refusal(ticket, CheckoutHeadReader.read(checkout)[0]):
        if not DeferredQuestion.owner_pending().filter(task_session__ticket=ticket).exists():
            record_stuck_transition_question(task, phase="shipping", ticket=ticket, refusal=refused)
        return False
    if checkout is not None:
        ticket.merge_extra(set_keys=cast("TicketExtra", worktree_bearings(checkout)))
    ticket.ship()
    ticket.save()
    return True


def queue_self_review_rework(ticket: Ticket, review: SelfReview, *, after: "Task | None" = None) -> None:
    """Queue *review*'s rework once per triggering completion, or at the cap ask an admin instead.

    Keyed on the review lineage, and after another coding or shipping completion on reworks newer than it:
    a replay never re-mints, yet a rework failed or cancelled before that completion is replaced once.
    A HOLD whose head the ticket has moved past queues nothing: its still-pending reworks fail instead.
    """
    if review.is_planning_hold:
        return
    if live := moved_head(ticket, review):
        _fail_pending_reworks(ticket, review, live=live)
        return
    candidates = ticket.tasks.filter(pk__gt=after.pk) if after is not None else ticket.tasks.all()
    if next(review_rework_tasks(candidates, review.task_pk), None) is not None:
        return
    from teatree.core.models.repeated_hold import queue_rework

    queue_rework(ticket, review)


def _retest_superseded_hold(ticket: Ticket, review: SelfReview, *, after: "Task", live: str) -> None:
    _fail_pending_reworks(ticket, review, live=live)
    if not may_retest_the_moved_head(ticket, review, after=after, live=live):
        return
    ticket.address_self_review(parent_task=after)
    ticket.save()


def _fail_pending_reworks(ticket: Ticket, review: SelfReview, *, live: str) -> None:
    """Fail the reworks of *review* no agent has claimed; a claimed one is left, an agent is on it."""
    reason = f"{HEAD_SUPERSEDED_PREFIX}code review HOLD at {review.reviewed_sha[:12]}, the ticket is now at {live[:12]}"
    pending = ticket.tasks.filter(status=ticket.tasks.model.Status.PENDING)
    for rework in review_rework_tasks(pending, review.task_pk):
        rework.fail(reason=reason, by_holder=False)


def advance_e2e_ticket(task: "Task", ticket: Ticket) -> bool:
    """Schedule the e2e review on a published green run; a first red run gets one repair, anything else stops."""
    if ticket.state not in PHASE_ACTING_STATES["e2e"] or ticket.role != Ticket.Role.AUTHOR:
        return False
    finding = e2e_finding(ticket)
    repairs = ticket.tasks.filter(phase="e2e", execution_reason__startswith=_RED_REPAIR_PREFIX).count()
    if finding.outcome is E2eOutcome.RED and repairs < RED_E2E_REPAIRS:
        counting = guarded_read("the targets of the e2e suite", counting_targets, neutral=SPEC_TARGETS).value
        reason = (
            f"{_RED_REPAIR_PREFIX} {finding.refusal} Find why it failed from the trace and fix the change or the "
            f"spec. Commit and push the fix first: the red run stays recorded at its head, and the evidence is "
            f"posted for the pushed head. Run the spec again with `t3 <overlay> run e2e <spec> --target local`, "
            f"post the evidence with `t3 <overlay> pr post-test-plan`, and record it with `t3 <overlay> lifecycle "
            f"record-e2e-run {ticket.pk} --spec <spec> --result green|red --head-sha <new head> "
            f"--posted-url <note link> --target local`. A spec the change adds or edits counts only where its suite "
            f"says: run it {own_build_on(counting)}, never on a deployed environment alone, and record it with "
            f"`{target_flag(counting)}`."
        )
        ticket.schedule_e2e_repair(reason=reason, parent_task=task)
        return False
    if finding.outcome is E2eOutcome.NO_RUN and ticket.e2e_exemption(used_counts=False):
        ticket.schedule_review(parent_task=task)
        return True
    if finding.outcome is not E2eOutcome.PUBLISHED_GREEN:
        record_stuck_transition_question(task, phase="e2e", ticket=ticket, refusal=finding.refusal)
        return False
    ticket.schedule_e2e_review(parent_task=task)
    return True


def advance_e2e_reviewed_ticket(task: "Task", ticket: Ticket) -> bool:
    """Resume the self-review on a passed e2e review; a HOLD sends its findings back to an e2e task."""
    if ticket.state not in PHASE_ACTING_STATES["e2e_reviewing"] or ticket.role != Ticket.Role.AUTHOR:
        return False
    review = SelfReview.of_task(task)
    if review is None or not is_current_head(ticket, review.reviewed_sha):
        refusal = "the e2e review returned no verdict for the current head of the ticket's checkout"
    elif review.verdict == ReviewVerdict.Verdict.MERGE_SAFE:
        ticket.schedule_review(parent_task=task)
        return True
    elif review.verdict != ReviewVerdict.Verdict.HOLD:
        refusal = f"the e2e review was {review.verdict or 'empty'}, so it neither passes nor holds the change"
    elif (laps := ticket.tasks.completed_in_phase("e2e_reviewing").count()) >= max_phase_iterations(
        ticket, "e2e_reviewing"
    ):
        refusal = f"the e2e review held the change {laps} times, so no further e2e task is queued"
    else:
        findings = "\n".join(review.rendered_findings(budget=_CAP_QUESTION_FINDINGS_BUDGET))
        reason = (
            f"E2e review HOLD at {review.reviewed_sha} (e2e review task {review.task_pk}): fix every finding below, "
            f"run the specs again through the e2e run command and post the evidence.\n{findings}"
        )
        ticket.schedule_e2e_repair(reason=reason, parent_task=task)
        return False
    record_stuck_transition_question(task, phase="e2e_reviewing", ticket=ticket, refusal=refusal)
    return False


def _advance_scoped_ticket(task: "Task", ticket: Ticket) -> bool:
    if ticket.state not in PHASE_ACTING_STATES["scoping"]:
        escalate_unmatched_phase_transition(task, phase="scoping", ticket=ticket)
        return False
    ticket.walk_to_work_started()
    ticket.save()
    return True


def _advance_planned_ticket(task: "Task", ticket: Ticket) -> bool:
    if ticket.state not in Ticket.EARLY_STATES or not (
        ticket.state == Ticket.State.WORK_STARTED or has_plan_decision(ticket)
    ):
        escalate_unmatched_phase_transition(task, phase="planning", ticket=ticket)
        return False
    ticket.walk_to_work_started()
    ticket.plan(parent_task=task, schedule_followup=task.mints_next_phase())
    ticket.save()
    return True


AUTHOR_PHASE_ADVANCES: "dict[str, Callable[[Task, Ticket], bool]]" = {
    "scoping": _advance_scoped_ticket,
    "planning": _advance_planned_ticket,
    "coding": advance_coded_ticket,
    "e2e": advance_e2e_ticket,
    "e2e_reviewing": advance_e2e_reviewed_ticket,
    "reviewing": advance_self_reviewed_ticket,
    "shipping": advance_shipped_ticket,
}


def phase_output_reached(ticket: Ticket, phase: str) -> bool:
    """Whether *ticket* sits at or past the state *phase*'s completion targets.

    The full author ladder, REVIEW_REQUESTED through DELIVERED included — which is what
    ``Ticket.has_completed_phase`` deliberately does NOT answer (it stops at PR_OPENED, so
    a shipped ticket in peer review reads as though shipping never happened). An
    off-ladder state (REVIEW_DELIVERED / IGNORED) and a free-form phase both hold no
    position to compare, so both answer ``False``.
    """
    target = _PHASE_TARGET_STATE.get(normalize_phase(phase))
    if target is None or ticket.state not in Ticket.State.values or ticket.state in Ticket.off_ladder_states():
        return False
    if target == Ticket.State.CODED and ticket.owes_self_review_rework():
        return False
    return Ticket.state_index(ticket.state) >= Ticket.state_index(target)


def _no_other_work_follows(task: "Task", ticket: Ticket) -> bool:
    return (
        not ticket.tasks.filter(pk__gt=task.pk).exists()
        and not ticket.tasks.exclude(pk=task.pk).filter(status__in=task.Status.active()).exists()
    )


def _planning_handoff_is_owed(task: "Task", ticket: Ticket) -> bool:
    return (
        ticket.is_settled
        or ticket.owes_planning_handoff_to(task)
        or not unparked(ticket.tasks.filter(status=task.Status.FAILED)).without_kept_claims().exists()
    )


def escalate_unmatched_phase_transition(task: "Task", *, phase: str, ticket: Ticket) -> None:
    """Escalate a genuine FSM wedge instead of the silent ``return False``.

    The FSM invariant: a lifecycle phase transition must never fail silently. When a
    completed phase task matches NO guard in :meth:`Task._apply_phase_transition`, the
    no-op is one of two things — an idempotent replay (the ticket has ALREADY advanced
    past this phase's target — a parallel child task, or a replay of an already-applied
    transition — expected, must NOT escalate), or a genuine wedge (the phase's work
    completed but the ticket is BEHIND the phase's target with no guard able to advance
    it — must escalate, never drop).

    The two are told apart by comparing the ticket's state position to the
    phase's target state: at-or-past target is an idempotent replay; behind
    target is a wedge. A free-form (non-lifecycle) phase has no target and
    is expected to no-op. A terminal/abandoned ticket is never a wedge.

    One at-or-past case is not a replay: a pre-merge planning task (a re-plan) that nothing
    followed owes its plan a coding task, so it queues one or records why it could not.
    """
    # REVIEW_DELIVERED/IGNORED are off the author ladder, where phase_output_reached answers False.
    if _PHASE_TARGET_STATE.get(phase) is None or ticket.state in Ticket.marker_release_states():
        return
    if phase_output_reached(ticket, phase):
        if (
            normalize_phase(phase) == "planning"
            and ticket.state in PHASE_ACTING_STATES["planning"]
            and _no_other_work_follows(task, ticket)
            and _planning_handoff_is_owed(task, ticket)
            and not task.recorded_by_hand()
        ):
            _queue_planned_work_or_refuse(task, ticket)
        return
    record_stuck_transition_question(task, phase=phase, ticket=ticket)


# The coding task a re-plan hands to carries this, so the relevance rule keeps it past the coding phase.
REPLAN_MARKER = "[re-plan]"


def _queue_planned_work_or_refuse(task: "Task", ticket: Ticket) -> None:
    try:
        ticket.schedule_planned_work(parent_task=task, marker=REPLAN_MARKER)
    except InvalidTransitionError as exc:
        record_stuck_transition_question(task, phase="planning", ticket=ticket, refusal=f"its plan has no task: {exc}")


def record_stuck_transition_question(task: "Task | None", *, phase: str, ticket: Ticket, refusal: str = "") -> None:
    """Record an FSM wedge once per completed task, INTERNAL, on the box's own health queue (§17.1 inv 9).

    Sticky across every row carrying the marker, answered or dismissed, so the replay sweep
    re-running the same latest task can never re-raise it; a new completed task is a new
    wedge and gets its own row. ``lifecycle_incident`` reads these rows as ``phase_wedge``.
    """
    source = task.pk if task else f"r{(terminal_reason_fingerprint(refusal) or '0' * 12)[:12]}"
    marker = PHASE_WEDGE_MARKER.format(ticket=ticket.pk, phase=phase, source=source)
    if DeferredQuestion.objects.filter(dedupe_marker=marker).exists():
        return
    where = ticket.issue_url or f"ticket {ticket.pk}"
    by_task = f" (task {task.pk})" if task else ""
    cause = refusal or f"no lifecycle transition matched from state {ticket.state!r}"
    DeferredQuestion.record(
        f"FSM wedge on {where}: the {phase!r} phase completed{by_task} but the ticket cannot advance: {cause}",
        task_session=task.session if task else None,
        dedupe_marker=marker,
        step_task=task,
    )


def _stuck_transition_reason(task: "Task") -> str:
    """The stuck-transition question *task*'s completion recorded instead of advancing its ticket, or ``""``."""
    marker = PHASE_WEDGE_MARKER.format(ticket=task.ticket_id, phase=normalize_phase(task.phase), source=task.pk)
    return DeferredQuestion.objects.filter(dedupe_marker=marker).values_list("question", flat=True).first() or ""


def phase_wedges_healed(questions: "Sequence[DeferredQuestion]") -> dict[int, str]:
    """Question pk -> reason, for each wedge row whose task was moved back over or ticket settled or advanced.

    Positive-only. "Moved past" needs the phase's output reached AND a task newer than the
    wedged one, so a refusal recorded on a ticket already past the phase stays pending
    until something acts on it.
    """
    from teatree.core.models.task import Task

    wedges = {
        question.pk: match
        for question in questions
        if (match := PHASE_WEDGE_MARKER_RE.match(question.dedupe_marker or question.tool_use_id))
    }
    tickets = Ticket.objects.annotate(newest_task_pk=Max("tasks__pk")).in_bulk(
        {int(match["ticket"]) for match in wedges.values()}
    )
    healed: dict[int, str] = {}
    for question_pk, match in wedges.items():
        ticket = tickets.get(int(match["ticket"]))
        if ticket is None:
            continue
        if (
            (task_pk := _wedged_task_pk(match))
            and (task := ticket.tasks.filter(pk=task_pk).first())
            and ticket.transitions.moved_back_over(task)
        ):
            healed[question_pk] = (
                f"ticket {ticket.pk} was moved back over the {match['phase']} wedge task {task.pk} ({ticket.state})"
            )
        elif ticket.state in Ticket.marker_release_states():
            healed[question_pk] = f"ticket {ticket.pk} is terminal ({ticket.state})"
        elif phase_output_reached(ticket, match["phase"]) and (ticket.newest_task_pk or 0) > _wedged_task_pk(match):
            healed[question_pk] = f"ticket {ticket.pk} moved past the {match['phase']} wedge ({ticket.state})"
        elif (
            normalize_phase(match["phase"]) == "planning"
            and phase_output_reached(ticket, "planning")
            and ticket.tasks.filter(status__in=Task.Status.active()).exists()
        ):
            healed[question_pk] = f"ticket {ticket.pk} carries its plan's work in an active task"
    return healed


def _wedged_task_pk(match: "re.Match[str]") -> int:
    """The completed task a wedge row was recorded for; 0 (any task is newer) for a refusal or a legacy row."""
    source = match["source"] or ""
    return int(source) if source.isdigit() else 0
