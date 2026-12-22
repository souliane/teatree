import logging
from typing import TYPE_CHECKING, ClassVar, cast

from django.db import models
from django_fsm import FSMField, transition

from teatree.core.forge_url import TICKET_DESCRIPTION_LIMIT
from teatree.core.managers import TicketManager
from teatree.core.modelkit.gate_registry import get_gate, get_resolver
from teatree.core.modelkit.review_state import ReviewState, reviewed_head
from teatree.core.modelkit.ticket_kind import TicketKind, TicketRole
from teatree.core.models.plan_decision import has_adequate_plan, has_plan_decision, non_work_item_refusal
from teatree.core.models.ticket_e2e_route import TicketE2eRouteModel
from teatree.core.models.ticket_evidence import (
    TicketEvidenceModel,
    anti_vacuity_is_complete,
    recorded_anti_vacuity_attestation,
)
from teatree.core.models.ticket_introspection import TicketIntrospectionModel
from teatree.core.models.ticket_ledger import retire_phase_ledger, stamp_reopened_over
from teatree.core.models.ticket_number import derive_issue_number
from teatree.core.models.ticket_overlay import TicketOverlayModel
from teatree.core.models.ticket_phase_sessions import TicketPhaseSessionModel
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY
from teatree.core.models.ticket_scheduling import PLANNING_HANDOFF_KEY, TicketSchedulingModel
from teatree.core.models.ticket_state_sets import TicketStateSetsModel
from teatree.core.models.ticket_status import TicketStatusModel, pr_open_hold
from teatree.core.models.ticket_worktree_checks import collect_dirty_worktree_paths, delivery_head_sha
from teatree.utils.url_slug import is_synthetic_loop_umbrella_url
from teatree.utils.url_slug import repo_namespaced_key as compute_repo_namespaced_key

logger = logging.getLogger(__name__)


def _check_plan_artifact(ticket: object) -> bool:
    return bool(get_gate("plan_artifact")(ticket))


if TYPE_CHECKING:
    from collections.abc import Iterable

    from teatree.core.managers import TaskQuerySet
    from teatree.core.models.merge_void import MergeVoid
    from teatree.core.models.task import Task
    from teatree.core.models.transition import TicketTransitionQuerySet
    from teatree.core.models.types import TicketExtra, TicketSiblingFields
    from teatree.core.models.worktree import Worktree


# Composed via Django abstract-model facets (the framework's own model-decomposition
# pattern) rather than composed attributes: the facets carry cohesive instance
# behaviour while every method stays reachable as ``ticket.foo()``, so the large
# consumer-facing API and the FSM state graph are preserved with zero call-site
# churn. The concrete class owns the fields, the state graph, and ``save``.
# ``models.Model`` is not re-listed as a base: every facet already derives from it
# via ``TicketFacet``, so it is redundant here.
def _reviewing_task_completed(ticket: object) -> bool:
    """``review`` guard — true once a reviewing-phase task has completed."""
    return cast("Ticket", ticket).tasks.completed_in_phase("reviewing").exists()


def _every_merge_request_reviewed(ticket: object) -> bool:
    return get_resolver("pull_request_owing_review")(ticket) is None


def _review_context_satisfied(ticket: object) -> bool:
    """``review`` guard — true once the review-context gate is satisfied."""
    return cast("Ticket", ticket).review_context_satisfied()


def _anti_vacuity_satisfied(ticket: object) -> bool:
    """Maker review cannot complete without its recorded anti-vacuity proof."""
    row = cast("Ticket", ticket)
    return (
        row.role == Ticket.Role.REVIEWER
        or bool(collect_dirty_worktree_paths(row))  # the body refuses uncommitted changes with the actionable error
        or not row.has_shippable_diff()
        or anti_vacuity_is_complete(recorded_anti_vacuity_attestation(row))
    )


def _has_open_self_review_hold(ticket: object) -> bool:
    return bool(get_gate("self_review_hold")(ticket))


def _reviewer_with_completed_review(ticket: object) -> bool:
    """Reviewer-role guard — a REVIEWER ticket whose reviewing task has completed."""
    row = cast("Ticket", ticket)
    return row.role == Ticket.Role.REVIEWER and row.tasks.completed_in_phase("reviewing").exists()


def _has_plan_decision(ticket: object) -> bool:
    return has_plan_decision(cast("Ticket", ticket))


def _has_adequate_plan(ticket: object) -> bool:
    return has_adequate_plan(cast("Ticket", ticket))


def _takes_scoping(ticket: object) -> bool:
    return non_work_item_refusal(cast("Ticket", ticket), phase="scoping") is None


def _takes_coding(ticket: object) -> bool:
    return non_work_item_refusal(cast("Ticket", ticket), phase="coding") is None


def _is_reviewer(ticket: object) -> bool:
    """Reviewer-role guard — true only for a REVIEWER-role ticket."""
    return cast("Ticket", ticket).role == Ticket.Role.REVIEWER


class Ticket(
    TicketOverlayModel,
    TicketPhaseSessionModel,
    TicketSchedulingModel,
    TicketE2eRouteModel,
    TicketEvidenceModel,
    TicketStatusModel,
    TicketStateSetsModel,
    TicketIntrospectionModel,
):
    if TYPE_CHECKING:
        # Reverse accessor for ``Task.ticket``'s ``related_name="tasks"``. Django
        # synthesises it at class-prep time, which no static checker can see, so
        # declare it here — annotation-only, never evaluated at runtime. Typed as
        # the QUERYSET rather than ``TaskManager`` because that manager is built
        # dynamically (``TaskTableManager.from_queryset(TaskQuerySet)``), so the name
        # holds a variable and cannot appear in a type expression; the related manager
        # exposes exactly this queryset's methods, which is what callers use.
        tasks: "TaskQuerySet[Task]"
        worktrees: "models.Manager[Worktree]"
        transitions: "TicketTransitionQuerySet"
        merge_voids: "models.Manager[MergeVoid]"

    class State(models.TextChoices):
        NOT_STARTED = "not_started", "Not started"
        SCOPED = "scoped", "Scoped"
        WORK_STARTED = "work_started", "Work started"
        PLAN_RECORDED = "plan_recorded", "Plan recorded"
        CODED = "coded", "Coded"
        TESTED = "tested", "Tested"
        SELF_REVIEWED = "self_reviewed", "Self-reviewed"
        PR_OPENED = "pr_opened", "PR opened"
        REVIEW_REQUESTED = "review_requested", "In peer review"
        MERGED = "merged", "Merged"
        RETRO_RECORDED = "retro_recorded", "Retro recorded"
        DELIVERED = "delivered", "Delivered"
        # Reviewer terminal — a posted external review is done, NOT author-merged
        # (DELIVERED); keeps a reviewer ticket off the board's "Landed" group.
        REVIEW_DELIVERED = "review_delivered", "Review delivered"
        IGNORED = "ignored", "Ignored"
        ON_HOLD = "on_hold", "On hold"

    Role = TicketRole
    Kind = TicketKind

    # The ship reconcile is PHASE-DRIVEN / state-complete, not an enumerated source
    # allow-list. The shipping gate already verified the aggregated cross-session phase
    # ledger (the single source of truth) before calling ``reconcile_reviewed``; the FSM
    # must follow the phases, not gate them behind a hand-maintained state list. Only
    # genuinely terminal/abandoned states are non-recoverable; EVERY other state is a
    # legal reconcile source, derived (not enumerated) so a state added later is
    # included.
    _SETTLED_STATES: ClassVar[frozenset[str]] = frozenset(
        {State.PR_OPENED, State.MERGED, State.DELIVERED, State.REVIEW_DELIVERED, State.IGNORED},
    )
    #: The rungs before PLANNED: an unplanned ticket here can still be routed to planning.
    EARLY_STATES: ClassVar[frozenset[str]] = frozenset({State.NOT_STARTED, State.SCOPED, State.WORK_STARTED})
    # The linear author work-state progression (excludes the terminal set and the
    # off-ladder REVIEW_REQUESTED/RETRO_RECORDED branch states). A ticket at index i has
    # produced every phase output up to and including index i — the ordering
    # ``has_completed_phase`` reads to tell a live phase apart from a superseded one.
    _WORK_STATE_ORDER: ClassVar[tuple[str, ...]] = (
        State.NOT_STARTED,
        State.SCOPED,
        State.WORK_STARTED,
        State.PLAN_RECORDED,
        State.CODED,
        State.TESTED,
        State.SELF_REVIEWED,
        State.PR_OPENED,
    )
    # The work-state each author phase PRODUCES on success. A FAILED task whose
    # phase output the ticket's FSM already reached is SUPERSEDED — an earlier
    # interrupted run left the dead row while the ticket advanced on its own — so
    # re-dispatching or escalating that task only floods the away-mode queue.
    _PHASE_PRODUCES_STATE: ClassVar[dict[str, str]] = {
        "planning": State.PLAN_RECORDED,
        "coding": State.CODED,
        "testing": State.TESTED,
        "reviewing": State.SELF_REVIEWED,
        "shipping": State.PR_OPENED,
    }
    # NOTE: a class-body comprehension cannot see the enclosing ``State``
    # (Python scoping); enumerate explicitly and assert completeness in a
    # test so a future added state is caught rather than silently dropped.
    _RECONCILE_SOURCE_STATES: ClassVar[list[str]] = [
        State.NOT_STARTED,
        State.SCOPED,
        State.WORK_STARTED,
        State.PLAN_RECORDED,
        State.CODED,
        State.TESTED,
        State.SELF_REVIEWED,
        State.REVIEW_REQUESTED,
        State.RETRO_RECORDED,
    ]
    # PR-merge reconcile catches every PRE-MERGED state. A PR can land while the FSM
    # still reads WORK_STARTED. The merge keystone calls ``reconcile_merged()``, which
    # targets MERGED from every pre-merged state (and is idempotent at MERGED).
    # RETRO_RECORDED/DELIVERED are past MERGED and must not be dragged backward; IGNORED
    # is abandoned.
    _MERGED_RECONCILE_SOURCE_STATES: ClassVar[list[str]] = [
        State.NOT_STARTED,
        State.SCOPED,
        State.WORK_STARTED,
        State.PLAN_RECORDED,
        State.CODED,
        State.TESTED,
        State.SELF_REVIEWED,
        State.PR_OPENED,
        State.REVIEW_REQUESTED,
        State.MERGED,
    ]

    overlay = models.CharField(max_length=255)
    issue_url = models.URLField(max_length=500, blank=True)
    variant = models.CharField(max_length=100, blank=True)
    repos = models.JSONField(default=list, blank=True)
    state = FSMField(max_length=32, choices=State.choices, default=State.NOT_STARTED)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.AUTHOR)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.FEATURE)
    extra = models.JSONField(default=dict, blank=True)
    context = models.TextField(blank=True, default="")
    SHORT_DESCRIPTION_MAX_LENGTH: ClassVar[int] = TICKET_DESCRIPTION_LIMIT
    short_description = models.CharField(max_length=SHORT_DESCRIPTION_MAX_LENGTH, blank=True, default="")
    # ``slack:<id>`` of the admin whose answer to one of its cards ordered the work; on-behalf actions run as that
    # admin.
    acting_admin = models.CharField(max_length=180, blank=True, default="")
    # Set to True when the remote forge returns HTTP 404; the disposition scanner
    # then excludes this ticket from future fetches.
    remote_missing = models.BooleanField(default=False)
    # Collision-free ``<repo-slug>#<issue-number>`` derived from `issue_url`
    #: a bare numeric IID may collide across repos, this key never
    # does. Blank when `issue_url` is a PR/MR reference, a bare number, or
    # any other non-issue shape — see `url_slug.repo_namespaced_key`.
    repo_namespaced_key = models.CharField(max_length=300, blank=True, default="", db_index=True)
    # Denormalized forge issue number (trailing digits of `issue_url`, blank when
    # there is none), kept in sync by ``save`` — the indexed backing that turns
    # ``_ticket_by_number`` from an O(all tickets) Python scan into an O(1)
    # lookup. The ``ticket_number`` property composes it with the pk fallback.
    issue_number = models.CharField(max_length=32, blank=True, default="", db_index=True)

    objects = TicketManager()

    class Meta:
        db_table = "teatree_ticket"
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["issue_url"],
                name="unique_nonempty_issue_url",
                condition=~models.Q(issue_url=""),
            ),
            models.UniqueConstraint(
                fields=["repo_namespaced_key"],
                name="unique_nonempty_repo_namespaced_key",
                condition=~models.Q(repo_namespaced_key=""),
            ),
        ]

    def __str__(self) -> str:
        return str(self.issue_url or f"ticket-{self.pk}")

    def save(
        self,
        force_insert: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        force_update: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        using: str | None = None,
        update_fields: "Iterable[str] | None" = None,
    ) -> None:
        if not self.overlay and self.issue_url and not is_synthetic_loop_umbrella_url(self.issue_url):
            self.overlay = self._infer_overlay()
        if not self.repo_namespaced_key and self.issue_url:
            self.repo_namespaced_key = compute_repo_namespaced_key(self.issue_url)
        self.issue_number = derive_issue_number(self.issue_url)
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def stamp_issue_title(self, title: str) -> list[str]:
        """Persist the forge issue *title* onto this ticket for the dashboard."""
        if not title:
            return []
        extra = self.extra if isinstance(self.extra, dict) else {}
        set_keys: TicketExtra = {}
        also_set: TicketSiblingFields = {}
        written: list[str] = []
        if not extra.get("issue_title"):
            set_keys["issue_title"] = title
            written.append("extra")
        if seed := self.short_description_seed(title):
            also_set["short_description"] = seed
            written.append("short_description")
        if written:
            self.merge_extra(set_keys=set_keys or None, also_set=also_set or None)
        return written

    @transition(field="state", source=State.NOT_STARTED, target=State.SCOPED, conditions=[_takes_scoping])
    def scope(
        self,
        *,
        issue_url: str | None = None,
        variant: str | None = None,
        repos: list[str] | None = None,
    ) -> None:
        if issue_url is not None:
            self.issue_url = issue_url
        if variant is not None:
            self.variant = variant
        if repos is not None:
            self.repos = repos

    @transition(field="state", source=[State.SCOPED, State.WORK_STARTED], target=State.WORK_STARTED)
    def start(self) -> None:
        """Schedule worktree provisioning + planning task."""

    @transition(
        field="state",
        source=State.WORK_STARTED,
        target=State.PLAN_RECORDED,
        conditions=[_check_plan_artifact],
    )
    def plan(self, *, parent_task: "Task | None" = None, schedule_followup: bool = True) -> None:
        """Advance WORK_STARTED → PLAN_RECORDED after a PlanArtifact record exists."""
        self._consume_pending_phase_tasks("planning")
        if schedule_followup:
            self.schedule_planned_work(parent_task=parent_task)

    @transition(field="state", source=State.PLAN_RECORDED, target=State.CODED)
    def code(self, *, parent_task: "Task | None" = None, schedule_followup: bool = True) -> None:
        get_gate("plan_currency")(self)  # refuse a thin or stale plan
        self._refuse_if_worktree_dirty("coding")
        self._consume_pending_phase_tasks("coding")
        if schedule_followup:
            self.schedule_testing(parent_task=parent_task)

    @transition(
        field="state",
        source=[State.NOT_STARTED, State.SCOPED, State.WORK_STARTED],
        target=State.CODED,
        conditions=[_has_plan_decision, _takes_coding],
    )
    def code_direct(self, *, parent_task: "Task | None" = None, schedule_followup: bool = True) -> None:
        """Advance an early ticket whose plan was recorded off the STARTED rung straight to CODED."""
        self._refuse_if_worktree_dirty("coding")
        self._consume_pending_phase_tasks("coding")
        if schedule_followup:
            self.schedule_testing(parent_task=parent_task)

    @transition(field="state", source=State.CODED, target=State.TESTED)
    def test(
        self, *, passed: bool | None = None, parent_task: "Task | None" = None, schedule_followup: bool = True
    ) -> None:
        """Record what the tests said: *passed* comes from their evidence, and a move by hand leaves it unsaid."""
        self._refuse_if_worktree_dirty("testing")
        extra = self._extra()
        extra["tests_passed"] = passed
        if head := delivery_head_sha(self):
            extra[TESTED_HEAD_KEY] = head
        self.extra = extra
        self._consume_pending_phase_tasks("testing")
        if schedule_followup:
            self.schedule_after_testing(parent_task=parent_task)

    @transition(
        field="state",
        source=State.TESTED,
        target=State.SELF_REVIEWED,
        conditions=[
            _reviewing_task_completed,
            _every_merge_request_reviewed,
            _review_context_satisfied,
            _anti_vacuity_satisfied,
        ],
    )
    def review(self, *, parent_task: "Task | None" = None, schedule_followup: bool = True) -> None:
        self._refuse_if_worktree_dirty("reviewing")
        self._consume_pending_phase_tasks("reviewing")
        if self.has_shippable_diff():
            # Shipping a held merge request is queued when the admin answers.
            if schedule_followup and not pr_open_hold(self):
                self.schedule_shipping(parent_task=parent_task)
            return
        logger.info(
            "Ticket %s reviewed with no shippable diff; skipping auto-shipping (likely meta or already-shipped work)",
            self.pk,
        )
        extra = self._extra()
        extra["shipping_skipped"] = "no shippable diff — likely meta or already-shipped work"
        self.extra = extra

    @transition(
        field="state",
        source=[State.TESTED, State.SELF_REVIEWED],
        target=State.CODED,
        conditions=[_has_open_self_review_hold],
    )
    def address_self_review(self, *, parent_task: "Task | None" = None, schedule_followup: bool = True) -> None:
        """Land the rework of a held self-review at CODED so it is re-tested and re-reviewed."""
        self._refuse_if_worktree_dirty("coding")
        self._consume_pending_phase_tasks("coding")
        extra = self._extra()
        extra.pop("shipping_hold", None)
        self.extra = extra
        if schedule_followup:
            self.schedule_testing(parent_task=parent_task)

    @transition(
        field="state",
        source=_RECONCILE_SOURCE_STATES,
        target=State.SELF_REVIEWED,
    )
    def reconcile_reviewed(self) -> None:
        """Phase-driven, state-complete FSM catch-up to SELF_REVIEWED.

        It asks nothing: the shipping gate checked the phase record first, or an admin decided it. No run names it
        (``core/gates/run_step_gate.py``).
        """
        if self.state != self.State.SELF_REVIEWED:
            self.merge_extra(pop_keys=["shipping_hold"])

    @transition(
        field="state",
        source=[
            State.NOT_STARTED,
            State.SCOPED,
            State.WORK_STARTED,
            State.PLAN_RECORDED,
            State.CODED,
            State.TESTED,
            State.SELF_REVIEWED,
            # A re-review at a pushed head completes on a ticket already REVIEW_DELIVERED; without this self-loop the
            # completion skips the transition and never records the new head as done (as for mark_review_no_action).
            State.REVIEW_DELIVERED,
        ],
        target=State.REVIEW_DELIVERED,
        conditions=[
            _reviewer_with_completed_review,
            _review_context_satisfied,
        ],
    )
    def mark_reviewed_externally(self) -> None:
        """Reviewer-role short-circuit: any pre-shipped state → REVIEW_DELIVERED."""
        sha = reviewed_head(self._extra())
        if self.issue_url and sha:
            # Locked read-modify-write, so a concurrent pr_urls / visual_qa writer keeps
            # reviewed_sha / last_review_state.
            self.merge_extra(set_keys={"discharged_sha": sha})

    @transition(
        field="state",
        source=[
            State.NOT_STARTED,
            State.SCOPED,
            State.WORK_STARTED,
            State.PLAN_RECORDED,
            State.CODED,
            State.TESTED,
            State.SELF_REVIEWED,
            # REVIEW_DELIVERED self-transition (this transition's own target)
            # makes a re-dispatched orphan's no-action path a no-op instead of
            # a TransitionNotAllowed crash. PR_OPENED/MERGED/IGNORED stay out —
            # an IGNORED→REVIEW_DELIVERED move would resurrect; Gap B reaps those.
            State.REVIEW_DELIVERED,
        ],
        target=State.REVIEW_DELIVERED,
        conditions=[_is_reviewer],
    )
    def mark_review_no_action(self) -> None:
        """Reviewer-role terminal disposition for a no-postable-action review."""
        sha = reviewed_head(self._extra())
        if self.issue_url and sha:
            # REVIEWED_NO_ACTION is kept on ``last_review_state`` because callers read it
            # there, and unlike APPROVED it drives no dismissal path. ``discharged_sha`` is
            # what survives the scanner overwriting that key with the live forge value.
            self.merge_extra(
                set_keys={
                    "discharged_sha": sha,
                    "last_review_state": ReviewState.REVIEWED_NO_ACTION.value,
                },
            )
        self._consume_pending_phase_tasks("reviewing")

    @transition(field="state", source=[State.SELF_REVIEWED, State.PR_OPENED], target=State.PR_OPENED)
    def ship(self) -> None:
        """Schedule push + PR creation."""
        self.refuse_unless_shippable()
        self._consume_pending_phase_tasks("shipping")
        self.merge_extra(pop_keys=["shipping_hold"])
        self.schedule_e2e_after_ship()

    @transition(field="state", source=State.PR_OPENED, target=State.REVIEW_REQUESTED)
    def request_review(self) -> None:
        self.refuse_unless_review_is_requestable()

    @transition(field="state", source=[State.REVIEW_REQUESTED, State.MERGED], target=State.MERGED)
    def mark_merged(self) -> None:
        """Schedule worktree teardown."""
        get_gate("merge_evidence")(self)

    @transition(
        field="state",
        source=_MERGED_RECONCILE_SOURCE_STATES,
        target=State.MERGED,
    )
    def reconcile_merged(self) -> None:
        """State-complete FSM catch-up to ``MERGED`` on PR-merge."""
        get_gate("merge_evidence")(self)
        self.merge_extra(pop_keys=["shipping_hold"])

    @transition(field="state", source=[State.MERGED, State.RETRO_RECORDED], target=State.RETRO_RECORDED)
    def retrospect(self) -> None:
        """Schedule retrospection I/O."""

    @transition(field="state", source=State.RETRO_RECORDED, target=State.DELIVERED)
    def mark_delivered(self) -> None:
        """Reach DELIVERED past the Definition-of-Done gates (the rubric one always applies)."""
        get_gate("fix_record_dod")(self)
        get_gate("rubric_verified")(self)
        get_gate("integration_review")(self)
        get_gate("critic")(self)

    @transition(field="state", source=[State.MERGED, State.DELIVERED], target=State.SELF_REVIEWED)
    def reopen_for_followup(self) -> None:
        """Reopen a terminally-shipped ticket to SELF_REVIEWED for a follow-up PR."""
        self.merge_extra(pop_keys=["shipping_hold"])
        stamp_reopened_over(self)

    @transition(field="state", source=[State.CODED, State.TESTED, State.SELF_REVIEWED], target=State.WORK_STARTED)
    def rework(self) -> None:
        self._drop_work_state()

    @transition(
        field="state",
        source=[State.CODED, State.TESTED, State.SELF_REVIEWED],
        target=State.PLAN_RECORDED,
        conditions=[_has_adequate_plan],
    )
    def recode(self) -> None:
        """Rework on the recorded plan: back to coding, so no second plan is written. The guard reads no remote."""
        self._drop_work_state()

    def _drop_work_state(self) -> None:
        extra = self._extra()
        extra.pop("tests_passed", None)
        extra.pop(PLANNING_HANDOFF_KEY, None)
        extra.pop("shipping_hold", None)
        self.extra = extra
        self._cancel_pending_tasks()

    @transition(
        field="state",
        source=[State.PR_OPENED, State.REVIEW_REQUESTED, State.MERGED, State.RETRO_RECORDED, State.DELIVERED],
        target=State.WORK_STARTED,
    )
    def reopen(self) -> None:
        """Reopen a post-ship ticket back to WORK_STARTED.

        DELIVERED is a source because it is otherwise the end of every path: a ticket
        owns its issue URL in each state but IGNORED, so a reopened issue behind a
        delivered ticket would be invisible to intake and to every reconcile rule.
        REVIEW_DELIVERED stays out — a reviewer ticket's ``issue_url`` IS a PR, which the
        board reconcile's PR rules already resolve.
        """
        extra = self._extra()
        extra.pop("tests_passed", None)
        extra.pop(PLANNING_HANDOFF_KEY, None)
        extra["reopened_from"] = self.state
        self.extra = extra
        self._cancel_pending_tasks()
        retire_phase_ledger(self)
        stamp_reopened_over(self)

    @transition(
        field="state",
        source=[
            State.NOT_STARTED,
            State.SCOPED,
            State.WORK_STARTED,
            State.PLAN_RECORDED,
            State.CODED,
            State.TESTED,
            State.SELF_REVIEWED,
            State.PR_OPENED,
            State.REVIEW_REQUESTED,
            State.MERGED,
            State.RETRO_RECORDED,
            State.ON_HOLD,
        ],
        target=State.IGNORED,
    )
    def ignore(self) -> None:
        extra = self._extra()
        extra["ignored_from"] = self.state
        self.extra = extra
