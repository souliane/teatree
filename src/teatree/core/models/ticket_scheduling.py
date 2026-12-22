import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final, NamedTuple, cast

from django.apps import apps
from django.db import transaction
from django.utils import timezone
from django_fsm import InvalidTransition, can_proceed

from teatree.core.forge_url import is_cadence_anchor_url
from teatree.core.modelkit.gate_registry import get_gate, get_resolver
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.models.carrier_freeze import refuse_frozen_mint
from teatree.core.models.errors import (
    DirtyWorktreeError,
    InvalidTransitionError,
    NoCurrentPlanError,
    SelfReviewReworkRefusedError,
)
from teatree.core.models.fix_record_types import ALREADY_FIXED_SHAPE
from teatree.core.models.plan_decision import (
    has_adequate_plan,
    has_plan_decision,
    refuse_non_work_item_mint,
    refuse_unplanned_mint,
)
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.task_lineage import review_rework_tasks
from teatree.core.models.ticket_data import TicketFacet
from teatree.core.models.ticket_worktree_checks import collect_dirty_worktree_paths, dispatch_worktree
from teatree.utils import git
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.managers import TaskQuerySet
    from teatree.core.models.review_checkout import MergeRequestReview
    from teatree.core.models.self_review import SelfReview
    from teatree.core.models.session import Session
    from teatree.core.models.task import Task
    from teatree.core.models.task_attempt import TaskAttempt
    from teatree.core.models.task_mint_result import MintResult
    from teatree.core.models.ticket import Ticket

logger = logging.getLogger(__name__)

REREAD_FIRST_CLAUSE: Final[str] = (
    "Re-read first: this task was minted from a hold, so the branch and the issue may have moved since. "
    "Read the branch's current HEAD and the issue's latest text before acting. "
    f"If the branch already holds the fix, make no new commit and return exactly {ALREADY_FIXED_SHAPE}."
)

_HOLD_EXTRA_KEYS: Final[tuple[str, ...]] = ("shipping_hold",)


def with_reread_first(reason: str) -> str:
    """*reason* with the re-read-first clause appended once; every producer of a hold-minted task calls it."""
    return reason if REREAD_FIRST_CLAUSE in reason else f"{reason}\n{REREAD_FIRST_CLAUSE}"


def reread_first_reason(reason: str, extra: Mapping[str, object] | None) -> str:
    """*reason* with the re-read-first clause appended when the ticket's *extra* records a hold."""
    if extra and any(key in extra for key in _HOLD_EXTRA_KEYS):
        return with_reread_first(reason)
    return reason


#: ``Ticket.extra`` key carrying the phase and reason a producer asked for across the planning rung.
PLANNING_HANDOFF_KEY = "planning_handoff"


def checkout_has_unpushed_commits(ticket: "Ticket") -> bool | None:
    """Whether the dispatch checkout holds commits its remote branch lacks; ``None`` when git cannot tell."""
    worktree = dispatch_worktree(ticket)
    if worktree is None:
        return False
    try:
        count = git.run_strict(
            repo=worktree.worktree_path,
            args=["rev-list", "--count", f"refs/remotes/origin/{worktree.branch}..HEAD"],
        )
        return int(count) > 0
    except (CommandFailedError, OSError, ValueError):
        return None


class SelfReviewRework(NamedTuple):
    rework: "Task | None"
    superseded: "list[Task]"


class TicketSchedulingModel(TicketFacet):
    """Fresh-session phase-task scheduling, orphan-task consumption, and the transition preflights."""

    if TYPE_CHECKING:
        # Reverse accessor for ``Task.ticket``'s ``related_name="tasks"`` — Django
        # synthesises it at class-prep time, invisible to a static checker.
        tasks: "TaskQuerySet[Task]"

    class Meta:
        abstract = True

    def schedule_planning(self: "Ticket", *, parent_task: "Task | None" = None, intent: str = "") -> "Task":
        """Create a fresh headless planning task after provisioning completes."""
        reason = "Auto-scheduled planning — produce a plan before coding"
        if intent.strip():
            reason = f"{reason}\n\nThe work this plan is for:\n{intent.strip()}"
        return self._schedule_phase_task("planning", reason, parent_task, require_author=True)

    def schedule_plan_reaffirm(self: "Ticket", *, refusal: str, parent_task: "Task | None" = None) -> "Task":
        """The planning pass a plan the currency gate refused is owed: reaffirm it against what moved, or re-plan."""
        return self.schedule_planning(
            parent_task=parent_task,
            intent=(
                f"The plan is not current: {refusal} Record a per-commit disposition (no conflict / compatible / "
                "conflict). If none conflicts, re-emit the plan at the new base_sha with that section; if one "
                "conflicts, re-plan."
            ),
        )

    def begin_planning(self: "Ticket", *, parent_task: "Task | None" = None, intent: str = "") -> "Task":
        """Walk an early-state author ticket up to WORK_STARTED and schedule its planning task.

        The transitions are load-bearing, not decoration: ``Ticket.plan``'s FSM source is
        exclusively WORK_STARTED, and ``Task._apply_phase_transition``'s planning branch is
        guarded on the same state — so a planning task scheduled on a NOT_STARTED ticket
        completes into ``escalate_unmatched_phase_transition`` and never reaches
        ``plan()`` -> ``schedule_coding()``. Scheduling planning WITHOUT them is the shape
        of the hourly wedge this replaces.

        Idempotent: past WORK_STARTED the ladder walk is skipped and ``schedule_planning``'s
        CAS returns the in-flight sibling, so a repeated call mints nothing. A ticket
        already past PLAN_RECORDED has no planning left to begin and is refused, so a
        mis-routed caller fails loudly rather than minting a phase task the FSM will
        never consume.

        The guard, the walk and the mint all read the ``select_for_update`` re-read
        (discipline, as ``Task._apply_phase_transition``): the drain
        materialises its candidate list first, so ``self`` is a snapshot by the time it
        arrives here. Guarding on the snapshot's state walks a concurrently-advanced
        ticket back down the ladder, and persisting through a full-row ``save`` writes
        the snapshot's ``extra`` back over a key another writer has since recorded —
        hence ``merge_extra``, whose own locked re-read carries the state.
        """
        refuse_non_work_item_mint(self, phase="planning")
        with transaction.atomic():
            locked = type(self).objects.select_for_update().get(pk=self.pk)
            if locked.state not in self.EARLY_STATES:
                msg = (
                    f"begin_planning requires an early state {sorted(self.EARLY_STATES)!r} (got state={locked.state!r})"
                )
                raise InvalidTransitionError(msg)
            locked.walk_to_work_started()
            locked.merge_extra(also_set={"state": locked.state})
            return locked.schedule_planning(parent_task=parent_task, intent=intent)

    def begin_planning_if_early_author(self: "Ticket", *, intent: str = "") -> "Task | None":
        """What an approved start does next, for the card and the admin's message alike: plan an early author ticket.

        An approved start on a loop's schedule row lets its loop run and plans nothing.
        """
        if (
            self.state in self.EARLY_STATES
            and self.role == self.Role.AUTHOR
            and not is_cadence_anchor_url(self.issue_url)
        ):
            return self.begin_planning(intent=intent)
        return None

    def walk_to_work_started(self: "Ticket") -> None:
        """Fire ``scope`` / ``start`` so a NOT_STARTED or SCOPED ticket sits where ``plan()`` can consume it."""
        if self.state == self.State.NOT_STARTED:
            self.scope()
        if self.state == self.State.SCOPED:
            self.start()

    def admits_implementing(self: "Ticket") -> bool:
        """Whether :meth:`schedule_implementing` can take work: a plan decision exists, or planning can still begin."""
        return has_plan_decision(self) or self.state in self.EARLY_STATES

    def schedule_implementing(self: "Ticket", phase: str, *, reason: str, parent_task: "Task | None" = None) -> "Task":
        """Mint *phase* on a planned ticket; route an unplanned early one to planning carrying *reason*.

        The routed request is recorded as the planning task's hand-off, so ``plan()``
        mints *phase* with *reason* — a debugging or e2e fix keeps its own agent through
        planning. Past the early states an unplanned ticket has no planning rung left to
        take, so the mint seam refuses it with ``NoPlanArtifactError``, unless it is an own
        merge request's fix round, which ``plan_missing_refusal`` lets through.
        """
        if has_plan_decision(self) or self.state not in self.EARLY_STATES:
            return self._schedule_phase_task(phase, reason, parent_task)
        planning = self.begin_planning(parent_task=parent_task, intent=reason)
        handoff = (self.extra or {}).get(PLANNING_HANDOFF_KEY) or {}
        if handoff.get("planning_task") != planning.pk:
            self.merge_extra(
                set_keys={
                    PLANNING_HANDOFF_KEY: {
                        "planning_task": planning.pk,
                        "phase": normalize_phase(phase),
                        "reason": reason,
                    }
                }
            )
        return planning

    def has_current_plan(self: "Ticket") -> bool:
        """The plan is adequate and the ``plan_currency`` gate, which fetches the target head, finds it not stale."""
        if not has_adequate_plan(self):
            return False
        try:
            return bool(get_gate("plan_currency")(self))
        except NoCurrentPlanError:
            return False

    def reopen_on_plan(self: "Ticket") -> None:
        """``reopen`` that does not plan again: a current plan resumes at PLAN_RECORDED, none at WORK_STARTED."""
        current = self.has_current_plan()
        self.reopen()
        if current:
            self.plan(schedule_followup=False)

    def owes_planning_handoff_to(self: "Ticket", task: "Task") -> bool:
        handoff = (self.extra or {}).get(PLANNING_HANDOFF_KEY) or {}
        return handoff.get("planning_task") == task.pk

    def schedule_planned_work(self: "Ticket", *, parent_task: "Task | None" = None, marker: str = "") -> "Task":
        """The first implementing task after planning: the phase a producer routed here for, else coding.

        The hand-off is spent by the mint, so a later re-plan starts from generic coding.
        """
        handoff = (self.extra or {}).get(PLANNING_HANDOFF_KEY)
        if not handoff or not handoff.get("phase"):
            return self.schedule_coding(parent_task=parent_task, marker=marker)
        phase = str(handoff["phase"])
        reason = str(handoff.get("reason") or f"Auto-scheduled {phase} — carry out the planned work")
        task = self._schedule_phase_task(
            phase,
            f"{marker} {reason}".strip() if normalize_phase(phase) == "coding" else reason,
            parent_task,
            require_author=True,
            gate="plan_currency" if normalize_phase(phase) == "coding" else None,
        )
        self.merge_extra(pop_keys=[PLANNING_HANDOFF_KEY])
        return task

    def schedule_coding(self: "Ticket", *, parent_task: "Task | None" = None, marker: str = "") -> "Task":
        """Create a fresh headless coding task after planning completes.

        Gated by ``plan_currency`` on the normal author PLAN_RECORDED→CODED flow
        (the same gate ``code()`` runs): no coding task for a thin/legacy or seam-stale
        plan. Synthetic corrective re-entries that mint a coding task directly are
        exempt; they route through :meth:`schedule_implementing`.
        """
        return self._schedule_phase_task(
            "coding",
            f"{marker} Auto-scheduled coding — implement the ticket".strip(),
            parent_task,
            require_author=True,
            gate="plan_currency",
        )

    def schedule_self_review_rework(
        self: "Ticket", review_task: "Task", review: "SelfReview", *, approach: str = ""
    ) -> "Task":
        """Mint the coding task that carries a held self-review's findings, parented on that review.

        *approach* leads the brief when the factory has changed how the findings are to be fixed.
        No ``plan_currency`` gate: a corrective re-entry, like :meth:`schedule_implementing`'s.
        """
        reason = f"{approach}\n{review.rework_reason()}" if approach else review.rework_reason()
        return self._schedule_phase_task("coding", with_reread_first(reason), review_task, require_author=True)

    def requeue_self_review_rework(self: "Ticket", review: "SelfReview", *, dry_run: bool = False) -> SelfReviewRework:
        """Supersede the ticket's active tasks and re-queue *review*'s rework, or return the one in flight.

        Refuses to fail a CLAIMED task: an agent is running it, and failing it under that agent strands the run.
        """
        # apps.get_model, not a direct import: task.py imports ticket.py at module scope (real cycle).
        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        with transaction.atomic():
            pending = self.tasks.pending_in_phase("coding").order_by("pk")
            in_flight = next(review_rework_tasks(pending, review.task_pk), None)
            if in_flight is not None:
                return SelfReviewRework(in_flight, [])
            active = list(self.tasks.filter(status__in=task_model.Status.active()).order_by("pk"))
            if claimed := [task for task in active if task.status == task_model.Status.CLAIMED]:
                names = ", ".join(f"task {task.pk} ({task.phase})" for task in claimed)
                msg = f"{names} is claimed by a running agent, and rework-hold would fail it"
                raise SelfReviewReworkRefusedError(msg, hint="Let it finish, or cancel it first, then retry.")
            if dry_run:
                return SelfReviewRework(None, active)
            self._cancel_pending_tasks()
            return SelfReviewRework(self.schedule_self_review_rework(self.tasks.get(pk=review.task_pk), review), active)

    def _schedule_phase_task(
        self: "Ticket",
        phase: str,
        reason: str,
        parent_task: "Task | None",
        *,
        require_author: bool = False,
        gate: str | None = None,
    ) -> "Task":
        return self._mint_phase_task(phase, reason, parent_task, require_author=require_author, gate=gate).task

    def _mint_phase_task(
        self: "Ticket",
        phase: str,
        reason: str,
        parent_task: "Task | None",
        *,
        require_author: bool = False,
        gate: str | None = None,
    ) -> "MintResult":
        """Shared fresh-session headless scheduler for the auto-FSM phase tasks.

        Optionally enforces ``role=author`` and runs an FSM ``gate`` (the
        plan-currency leak-close), then mints the ``phase`` Session + headless Task.
        The session ``agent_id`` is the ``phase`` (``reviewing`` uses ``review``).
        An implementing phase on a ticket with no plan decision raises ``NoPlanArtifactError``
        before anything is written.

        The create itself, its in-flight and same-input twins and the relevance refusal are
        ``teatree.core.factory.phase_task_mint.mint_task``, reached through its resolver.
        """
        session_model = cast("type[Session]", apps.get_model("core", "Session"))
        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        if require_author and self.role != self.Role.AUTHOR:
            msg = f"schedule_{phase} requires role=author (got role={self.role!r})"
            raise InvalidTransitionError(msg)
        refuse_non_work_item_mint(self, phase=phase)
        candidate = task_model(ticket=self, phase=phase, execution_reason=reason, parent_task=parent_task)
        refuse_unplanned_mint(self, phase=phase, task=candidate)
        refuse_frozen_mint(self, phase=phase)
        candidate.execution_reason = reread_first_reason(reason, self.extra)
        if gate is not None:
            get_gate(gate)(self)
        with transaction.atomic():
            if normalize_phase(phase) == "shipping":
                type(self).objects.select_for_update().get(pk=self.pk).refuse_held_shipping()
            agent_id = "review" if normalize_phase(phase) == "reviewing" else phase
            minted = get_resolver("mint_task")(
                candidate,
                open_session=lambda: session_model.objects.create(ticket=self, agent_id=agent_id),
            )
            return cast("MintResult", minted)

    def schedule_testing(
        self: "Ticket",
        *,
        parent_task: "Task | None" = None,
        reason: str = "Auto-scheduled testing — run + QA the coding work",
    ) -> "Task":
        """Create a fresh headless testing task after coding completes, or a retry carrying *reason*."""
        return self._schedule_phase_task("testing", reason, parent_task)

    def schedule_review(self: "Ticket", *, parent_task: "Task | None" = None, reason: str = "") -> "Task":
        """Create a fresh headless review+retro task (new session), bound to one merge request when it has several."""
        return self.mint_review(parent_task=parent_task, reason=reason).task

    def mint_review(self: "Ticket", *, parent_task: "Task | None" = None, reason: str = "") -> "MintResult":
        """:meth:`schedule_review`, saying whether it created the task or reused the one already in flight."""
        if not reason:
            bound = cast("MergeRequestReview | None", get_resolver("pull_request_to_review")(self))
            reason = bound.reason if bound else "Auto-scheduled review + retro — fresh agent, no bias"
        return self._mint_phase_task("reviewing", reason, parent_task)

    def schedule_shipping(self: "Ticket", *, parent_task: "Task | None" = None, reason: str = "") -> "Task":
        """Create an INTERACTIVE shipping task; the push proceeds without waiting for approval.

        Shipping is a loop-dispatched phase (``(author, shipping)`` →
        ``t3:shipper``), so it runs as an in-session sub-agent
        (subscription-covered), never a metered detached headless-SDK run.
        """
        reason = reason or "Auto-scheduled shipping — push will proceed without waiting for approval"
        return self._schedule_phase_task("shipping", reason, parent_task)

    def _cancel_pending_tasks(self) -> None:
        """Fail all pending/claimed tasks when reworking, each naming rework as its cause."""
        from teatree.core.models.task import Task

        for task in self.tasks.filter(status__in=Task.Status.active()):  # type: ignore[attr-defined]  # Django reverse FK
            task.fail(
                reason=f"{SUPERSEDED_PREFIX}ticket reworked — this task's phase is being redone",
                by_holder=False,
            )

    def _refuse_if_worktree_dirty(self: "Ticket", phase: str) -> None:
        """Preflight gate: refuse the transition if a worktree is tracked-dirty.

        Run at the top of the ``code``/``test``/``review``/``ship``
        transition bodies. Dirty-collection rule and the no-auto-stash/
        lease-reaper rationale live on :func:`collect_dirty_worktree_paths`. On dirty: a loud
        :class:`DirtyWorktreeError`
        names the dirty worktree(s) and the transition does not advance.
        Transition callers wrap their writes in ``transaction.atomic``;
        the sync preflight has no writes to roll back.
        """
        dirty = collect_dirty_worktree_paths(self, strict=True)
        if not dirty:
            return
        joined = ", ".join(dirty)
        msg = (
            f"Refusing the '{phase}' transition for ticket {self} — uncommitted tracked "
            f"changes in worktree(s): {joined}. Commit or discard them, then retry. "
            f"(No auto-stash: teatree worktrees share one .git, so a stash is repo-global "
            f"and could clobber another branch.)"
        )
        raise DirtyWorktreeError(msg)

    def refuse_unless_shippable(self: "Ticket") -> None:
        """Raise what ``ship()`` would refuse with, without transitioning — the preflight before any push."""
        if not can_proceed(self.ship):
            msg = f"Can't switch from state '{self.state}' using method 'ship'"
            raise InvalidTransition(msg, object=self, method=self.ship)
        self._refuse_if_worktree_dirty("shipping")
        get_gate("fix_record_dod")(self)

    def complete_ship_after_pr_open(self: "Ticket") -> None:
        self.ship()
        self.release_opened_mr()

    def release_opened_mr(self: "Ticket") -> bool:
        """Once the e2e gate lets the opened MR's review go out, queue its self-review note; ``False`` before that.

        The review itself is requested only once every open MR records its review request.
        """
        if self.state != self.State.PR_OPENED or not self._e2e_allows_review():
            return False
        get_resolver("publish_once_committed")(int(self.pk))
        if self.review_is_requestable():
            self.request_review()
        return True

    def request_review_when_ready(self: "Ticket") -> bool:
        """Request the review an opened MR waited for, once every review-request gate passes; ``False`` otherwise."""
        if self.state != self.State.PR_OPENED or not self.review_is_requestable():
            return False
        self.request_review()
        self.save()
        return True

    def refuse_unless_review_is_requestable(self: "Ticket") -> None:
        get_gate("e2e_before_review")(self)
        if awaiting := [str(pr) for pr in PullRequest.objects.filter(ticket=self).awaiting_review_request()]:
            msg = (
                f"Refusing the review request for ticket {self} — no recorded review request on {', '.join(awaiting)}."
            )
            raise InvalidTransitionError(msg)

    def _e2e_allows_review(self: "Ticket") -> bool:
        try:
            get_gate("e2e_before_review")(self)
        except InvalidTransitionError:
            return False
        return True

    def review_is_requestable(self: "Ticket") -> bool:
        try:
            self.refuse_unless_review_is_requestable()
        except InvalidTransitionError:
            return False
        return True

    def _consume_pending_phase_tasks(self, phase: str) -> None:
        """Mark non-terminal tasks for ``phase`` as COMPLETED.

        FSM transitions advance ticket state via two paths: the task-driven
        chain (``Task.complete()`` → ``_advance_ticket()`` → transition body),
        and direct CLI/API calls (e.g. ``pr.py`` calling ``ticket.ship()``).
        On the task-driven path the task is already COMPLETED before this runs
        — the filter is empty and this is a no-op. On the direct path the
        previously-scheduled phase task is orphaned in PENDING/CLAIMED and
        would be picked up later as a zombie session; consume it now.

        Matches any accepted phase spelling via ``pending_in_phase`` (the consume-side
        mirror of the ``completed_in_phase``): a raw ``phase=phase`` filter would miss a
        task stored under a short verb (``review``). A never-run coding follow-up
        remains pending while its checkout holds commits the remote branch has not
        received.

        The bulk ``UPDATE`` is deliberate — a per-row ``save()`` would re-enter
        the ``post_save`` headless auto-enqueue — so the sessions the terminal
        task's ``post_save`` receiver would have closed are closed here instead;
        without that the orphaned task's session stays open forever, which is the
        very zombie this consume exists to prevent.
        """
        from teatree.core.models.session import Session
        from teatree.core.models.task import Task

        task_attempt_model = cast("type[TaskAttempt]", apps.get_model("core", "TaskAttempt"))

        pending = list(Task.objects.pending_in_phase(phase).filter(ticket=self))
        keep_for_push = phase in {"coding", "debugging"} and checkout_has_unpushed_commits(cast("Ticket", self))
        consumed = []
        for task in pending:
            has_attempt = task.attempts.exists()
            if keep_for_push and not has_attempt:
                continue
            if not has_attempt:
                task_attempt_model.objects.create(  # no-usage: superseded before an agent turn
                    task=task,
                    ended_at=timezone.now(),
                    exit_code=1,
                    error=f"{SUPERSEDED_PREFIX}phase transition consumed an unrun {phase} task",
                )
            consumed.append(task.pk)
        if not consumed:
            return
        consumed_ids = set(consumed)
        sessions = list(Session.objects.filter(pk__in=[task.session_id for task in pending if task.pk in consumed_ids]))
        Task.objects.filter(pk__in=consumed).update(
            status=Task.Status.COMPLETED,
            claimed_at=None,
            claimed_by="",
            lease_expires_at=None,
            heartbeat_at=None,
        )
        for session in sessions:
            session.close_if_idle()
