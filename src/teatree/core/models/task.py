from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, ClassVar, cast

from django.db import models, transaction
from django.db.models import Q
from django_fsm import FSMField, TransitionNotAllowed

from teatree.core.claim_liveness import RELEASED_CLAIM
from teatree.core.managers import TaskManager
from teatree.core.modelkit.git_observations import WorktreeProbeUnverifiableError
from teatree.core.modelkit.phases import SUBAGENT_BY_PHASE, normalize_phase, phase_spellings
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.modelkit.task_status import TaskStatus
from teatree.core.modelkit.ticket_card_title import shown_ticket_title
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.external_delivery import not_under_external_delivery_q
from teatree.core.models.git_outside_the_lock import prepare_coding_exit
from teatree.core.models.plan_decision import (
    non_work_item_refusal,
    refuse_coordinating_mint,
    refuse_non_work_item_mint,
    refuse_unplanned_mint,
)
from teatree.core.models.session import Session
from teatree.core.models.task_attempt_settlement import AttemptInput
from teatree.core.models.task_attempt_settlement import complete_with_attempt as _complete_with_attempt
from teatree.core.models.task_claim import atomic_after_checkout_exit
from teatree.core.models.task_claim import claim as _claim_task
from teatree.core.models.task_claim import complete_claimed as _complete_claimed_task
from teatree.core.models.task_claim import fail as _fail_task
from teatree.core.models.task_claim import fail_claimed as _fail_claimed_task
from teatree.core.models.task_claim import renew_lease as _renew_task_lease
from teatree.core.models.task_claim import window_parked as _window_parked
from teatree.core.models.task_continuation import continuation_on_requeue
from teatree.core.models.task_phase_disposition import (
    AUTHOR_PHASE_ADVANCES,
    _complete_reviewer_task_transition,
    _stuck_transition_reason,
    escalate_unmatched_phase_transition,
    transition_source_states,
)
from teatree.core.models.task_phase_slot import active_phase_constraint, reopen_phase_task
from teatree.core.models.task_supersession import superseded_at_completion as _superseded_at_completion
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_start_record import refuse_unapproved_start
from teatree.core.models.types import SlackAnswerContext
from teatree.core.telemetry.admission import record_lifecycle_transition

if TYPE_CHECKING:
    from teatree.core.models.task_attempt import TaskAttempt

#: Every column a claim writes, so the ``update_fields`` lists that release one cannot drift
#: from :meth:`Task.clear_claim` nor from the compare-and-swap releases that splat
#: :data:`~teatree.core.claim_liveness.RELEASED_CLAIM` — a released claim that kept a stale
#: ``owner_pid`` would report a dead owner as the executor of whoever holds the row next.
CLAIM_FIELDS = tuple(RELEASED_CLAIM)
UNPUBLISHED_CHECKOUT_KEY = "unpublished_checkout"


def _advance_tested_ticket(task: "Task", ticket: Ticket) -> bool:
    from teatree.core.models.task_testing_gate import advance_tested_ticket

    return advance_tested_ticket(task, ticket)


_PHASE_ADVANCES = {**AUTHOR_PHASE_ADVANCES, "testing": _advance_tested_ticket}


class Task(models.Model):  # noqa: PLR0904  # gate-relax[complexity_suppression]: the methods are the transitions and claims of one row.
    attempts: "models.Manager[TaskAttempt]"

    if TYPE_CHECKING:
        # Django synthesises these at class-prep time, so a static checker cannot see them.
        id: int
        ticket_id: int
        session_id: int
        parent_task_id: int | None
        child_tasks: "models.Manager[Task]"

        def get_status_display(self) -> str: ...

    Status = TaskStatus

    class SessionContinuation(models.TextChoices):
        """Which conversation a dispatch of this task carries — a decision, never a guess.

        Phase equality answered neither half: ``spawn_child_tasks`` mints ordinary
        same-phase children that must start fresh, and a retry that reopens the SAME row
        keeps its original ``parent_task``, so no parent-chain walk reaches its own attempt.
        """

        FRESH = "fresh", "Fresh"
        PARENT = "parent", "Resume parent"
        SELF = "self", "Resume self"

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="tasks")
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="tasks")
    parent_task = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="child_tasks",
    )
    subject = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    phase = models.CharField(max_length=64, blank=True)
    loop_duty = models.CharField(max_length=64, blank=True, default="", db_default="")
    # Parts, continuations and independently keyed dispatches do not compete for the root phase.
    owns_phase_slot = models.BooleanField(default=True, db_default=True)
    execution_reason = models.TextField(blank=True)
    # The digest of what the task was minted from; blank for a phase with no key.
    input_key = models.CharField(max_length=64, blank=True, default="", db_default="", db_index=True)
    session_continuation = models.CharField(
        max_length=8,
        choices=SessionContinuation.choices,
        default=SessionContinuation.FRESH,
        db_default=SessionContinuation.FRESH,
    )
    # Why this task FAILED, as distinct from ``execution_reason`` (why it was
    # SCHEDULED). Written only by :meth:`fail`, which REQUIRES a reason, so no failure
    # path can land a task in FAILED carrying no cause; cleared by :meth:`reopen`.
    # ``failure_kind`` is the :class:`~teatree.core.modelkit.task_failure_taxonomy.FailureKind`
    # name derived from it, stored rather than re-derived per read so the task listing
    # stays one query and so failures are groupable by cause in the DB.
    failure_reason = models.TextField(blank=True, default="")
    failure_kind = models.CharField(max_length=32, choices=FailureKind.choices, blank=True, default="")
    status = FSMField(max_length=32, choices=Status.choices, default=Status.PENDING)
    claimed_at = models.DateTimeField(null=True, blank=True)
    orphaned_claim = models.JSONField(null=True, blank=True)
    claimed_by = models.CharField(max_length=255, blank=True)
    claimed_by_session = models.CharField(max_length=255, blank=True, default="")
    # db_default: a generation predating this column must still INSERT a valid row.
    claimed_generation = models.CharField(max_length=40, blank=True, default="", db_default="")
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    # The OS process currently executing this claim, so a sweep can tell a stalled
    # worker from a dead one — a lapsed lease is evidence about the LEASE, not the process.
    # The namespace rides along because a bare pid means nothing outside the namespace it
    # was recorded in: each service in the deployment has its own, so the same
    # integer names a different process — or none — depending on who reads it.
    owner_pid = models.PositiveIntegerField(null=True, blank=True)
    # ``db_default`` beside the Python default is load-bearing, not belt-and-braces:
    # Django never persists a Python ``default`` into the column, so the ``AddField``
    # produced a NOT NULL column with NO DB default. An INSERT from a process whose model
    # class predates the field OMITS it and writes NULL, and the
    # ``IntegrityError`` would roll back a completed run. The claim gate protects processes running the new
    # code; this protects every process, including ones older than the gate itself.
    owner_pid_namespace = models.CharField(max_length=64, blank=True, default="", db_default="")
    # SET once when a drive begins, CLEARED once when it ends — never
    # periodically renewed, so a memory-thrashed event loop that cannot heartbeat still
    # recorded it before the stall began. The cross-process twin of claim_liveness's
    # in-memory ``driving`` registry: a sweep running in a SEPARATE loops_tick subprocess
    # cannot see that registry, but can read this column plus verify owner_pid is alive.
    owner_driving_since = models.DateTimeField(null=True, blank=True)
    # The usage-window park gate. When a dispatch hits an exhausted usage window the
    # task is returned to the queue PENDING with ``not_before`` = the window's re-arm
    # instant; the claim path skips it until then, so a parked task never re-dispatches
    # into the same 429. Null (every task that was never limit-parked) leaves the claim
    # path unaffected.
    not_before = models.DateTimeField(null=True, blank=True)
    # When this row was last handed to the task runner. A row is PENDING both
    # before and after that handoff, so without the stamp an admission a chokepoint has
    # just made is invisible to the next probe, and a burst of cheap rows
    # could outrun the lane ceiling. Stamped by ``TaskQuerySet.record_admission`` at every
    # admission chokepoint; null = never admitted.
    admitted_at = models.DateTimeField(null=True, blank=True)
    # The person whose own credential pool the task's first run settled on; blank until a run settles one.
    account_owner = models.TextField(blank=True, default="", db_default="")
    result_artifact_path = models.CharField(max_length=500, blank=True)
    # How many times this row's lapsed lease has been reclaimed and re-offered. The
    # re-offer budget is counted HERE rather than over ``TaskAttempt`` because a
    # dispatch that never records its outcome leaves the attempt ledger frozen, so the
    # per-phase iteration budget never advances and nothing bounds the re-offer loop.
    reclaim_count = models.PositiveIntegerField(default=0)
    # Idempotency stamp of the to-do sweep. The sweep scanner marks a task
    # checked via an atomic conditional UPDATE before verifying its artifact,
    # so two concurrent ticks never double-verify (or double-complete) the
    # same task. Null = never swept.
    last_sweep_check_ts = models.DateTimeField(null=True, blank=True)
    # The Slack message this task answers: its thread, its words and what became of it. Kept on the
    # task, not the ticket, so the one standing conversation row hosts every thread and each answer
    # still goes to the thread of the message that asked it. A follow-up on the same ticket inherits it.
    slack_origin = models.JSONField(default=dict, db_default={}, blank=True)  # ty: ignore[no-matching-overload] — django-stubs omits JSONField.db_default

    objects = TaskManager()

    class Meta:
        db_table = "teatree_task"
        constraints: ClassVar = [active_phase_constraint(TaskStatus.active())]

    def __str__(self) -> str:
        return f"task-{self.pk}"

    def save(self, *args: object, **kwargs: object) -> None:
        if (
            self._state.adding
            and self.owns_phase_slot
            and (self.parent_task_id is not None or self.ticket.is_standing_conversation())
        ):
            self.owns_phase_slot = False
        if self._state.adding and not self.slack_origin and self.parent_task_id is not None:
            inherited = (
                Task.objects.filter(pk=self.parent_task_id, ticket_id=self.ticket_id)
                .values_list("slack_origin", flat=True)
                .first()
            )
            if isinstance(inherited, dict) and inherited:
                self.slack_origin = inherited
        super().save(*args, **kwargs)  # ty: ignore[invalid-argument-type]

    def slack_answer_context(self) -> SlackAnswerContext:
        """This task's own Slack message, over what its ticket recorded; a standing row records nothing itself."""
        own = self.slack_origin if isinstance(self.slack_origin, dict) else {}
        return cast("SlackAnswerContext", {**self.ticket.slack_answer_context(), **own})

    def merge_slack_origin(self, **updates: object) -> None:
        """Stamp *updates* onto this task's own Slack origin, leaving its other keys untouched."""
        self.slack_origin = {**(self.slack_origin if isinstance(self.slack_origin, dict) else {}), **updates}
        Task.objects.filter(pk=self.pk).update(slack_origin=self.slack_origin)

    def display_subject(self) -> str:
        """A human-readable one-line description of the work this task is about.

        Prefers an explicitly stored ``subject``, then the work item the task targets
        (the ticket's terminal-friendly summary or its cached tracker title), and last
        the ``#N phase`` shape. Never returns the bare phase token alone, which says
        nothing on the statusline.
        """
        if self.subject.strip():
            return self.subject.strip()
        title = shown_ticket_title(self.ticket.card_description, self.ticket.extra)
        number = self.ticket.ticket_number
        if title.strip():
            return f"#{number} {title.strip()}"
        if self.phase:
            return f"#{number} {self.phase}"
        return f"#{number}"

    @classmethod
    def loop_dispatched(cls, *, role: str, phase: str) -> bool:
        """True iff ``(role, phase)`` has a registered phase sub-agent.

        Pure registry membership (``SUBAGENT_BY_PHASE``): such a pair is worked by
        that agent, and a pair with no registered agent is free-form work the
        generic runner takes. Either way the task runs through
        ``core.tasks.execute_task``.
        """
        from teatree.core.modelkit.phases import subagent_for_phase

        return bool(subagent_for_phase(role, phase))

    @staticmethod
    def dispatchable_q(*, include_free_form: bool = False) -> Q:
        """Select work on eligible tickets, optionally including unregistered phases for operator triage."""
        admissible_state = ~Q(ticket__state__in=Ticket.in_flight_excluded_states()) | Q(
            ticket__role=Ticket.Role.REVIEWER, ticket__state=Ticket.State.REVIEW_DELIVERED
        )
        eligible = admissible_state & not_under_external_delivery_q()
        if include_free_form:
            return eligible
        role_phase = Q(pk__in=[])
        for role, phase in SUBAGENT_BY_PHASE:
            role_phase |= Q(ticket__role=role, phase__in=phase_spellings(phase))
        return role_phase & eligible

    def claim(
        self,
        *,
        claimed_by: str,
        claimed_by_session: str = "",
        lease_seconds: int = 300,
        cleanup_unknown_overlay: bool = False,
    ) -> None:
        _claim_task(
            self,
            claimed_by=claimed_by,
            claimed_by_session=claimed_by_session,
            lease_seconds=lease_seconds,
            cleanup_unknown_overlay=cleanup_unknown_overlay,
        )
        self.observe_transition("task.claimed")

    def observe_transition(self, kind: str, cause: str = "none") -> None:
        """Record a committed lifecycle change, including manager-side CAS writes."""
        transaction.on_commit(
            partial(
                record_lifecycle_transition,
                kind=kind,
                entity_id=self.pk,
                ticket_id=self.ticket.pk,
                task_id=self.pk,
                cause=cause,
            )
        )

    def renew_lease(self, *, lease_seconds: int = 300) -> None:
        _renew_task_lease(self, lease_seconds=lease_seconds)

    def is_window_parked(self, now: datetime | None = None) -> bool:
        return _window_parked(self, now)

    def complete(self, *, result_artifact_path: str = "") -> None:
        """Mark the task COMPLETED and advance its ticket; split-part Git merges wait for commit.

        The task ``save()`` and the FSM transition in ``_advance_ticket`` are wrapped in
        a single ``transaction.atomic``. A crash between two separate writes would leave
        the task COMPLETED and the ticket on its old state, which neither
        ``reap_stale_claims`` nor ``reclaim_orphaned_claims`` can rescue. In one
        transaction either both writes land or neither does. Split parts merge after
        completion commits; replay recovers interruptions.
        ``replay_orphaned_transitions`` is the boot/tick safety net for rows that
        slipped through before the fix or any future seam.

        ``complete_claimed`` refuses the write when a rival reclaimed the
        row under this worker, raising ``LeaseLostError``. A run whose ticket's
        state moved past its phase while it ran lands FAILED as superseded and
        does not advance the ticket.
        """
        with (
            prepare_coding_exit(self),
            self.ticket.read_git_before_completing(self.phase, strict=True),
            atomic_after_checkout_exit(self),
        ):
            if superseded := _superseded_at_completion(self):
                self.fail_claimed(reason=superseded)
                return
            _complete_claimed_task(self, result_artifact_path=result_artifact_path)
            self._advance_ticket()
            self.observe_transition("task.completed")

    def complete_surfacing_advance_failure(self, *, result_artifact_path: str = "") -> str:
        """Complete the task; on a TYPED FSM-advance refusal, keep the task done.

        The operator out-of-band-done path (``tasks complete``): a
        deliberate gate refusal during the auto-advance — a ``planning`` task on
        a ticket with no ``PlanArtifact`` (``NoPlanArtifactError``), a dirty
        worktree (``DirtyWorktreeError``), a missing shipping attestation
        (``QualityGateError``), or any ``TransitionNotAllowed`` — must NOT wedge
        the task ``claimed`` by rolling back the completion. The task-completion
        bookkeeping commits in its OWN boundary, then the FSM advance runs in a
        SEPARATE one; a typed refusal there is returned (caller surfaces it
        loudly) instead of propagating to roll back the completion. The
        ``replay_orphaned_transitions`` boot/tick sweep fires the transition
        later once the gate is satisfied. Returns ``""`` on a clean advance,
        else the refusal reason or the stuck-transition question a gate recorded.

        ``complete()`` keeps its single-atomic coupling for the loop /
        headless callers; this is the deliberate operator-only decoupling.
        """
        from teatree.core.models.errors import QualityGateError

        with atomic_after_checkout_exit(self):
            _complete_claimed_task(self, result_artifact_path=result_artifact_path)
            self.observe_transition("task.completed")
        try:
            with self.ticket.read_git_before_completing(self.phase, strict=True):
                self._advance_ticket()
        except (InvalidTransitionError, QualityGateError, TransitionNotAllowed, WorktreeProbeUnverifiableError) as exc:
            return str(exc) or exc.__class__.__name__
        return _stuck_transition_reason(self)

    def _advance_ticket(self) -> None:
        """Auto-advance ticket state based on the completed task's phase.

        Each phase's completion triggers the matching FSM transition, which in
        turn auto-schedules the next-phase task via the ``schedule_*`` methods
        on ``Ticket``. The guards on ``self.phase`` + ``ticket.state`` make
        this safe for repeat calls (e.g. parallel child tasks): once a ticket
        has advanced, later calls find the state mismatch and no-op.
        """
        if self._last_attempt_needs_user_input():
            from teatree.core.models.task_handoff import park_for_user_input

            park_for_user_input(self)
            return
        if not self.review_skipped():
            self._record_phase_visit()
        self._apply_phase_transition()

    def review_skipped(self) -> bool:
        """Whether the latest attempt records a deliberate no-review disposition."""
        if normalize_phase(self.phase) != "reviewing":
            return False
        last_attempt = self.attempts.effective().order_by("-pk").first()
        return bool(last_attempt and (last_attempt.result or {}).get("review_skipped"))

    def mints_next_phase(self) -> bool:
        """A hand record and a run over unpublished work leave the next phase to the sweep."""
        last_attempt = self.attempts.effective().order_by("-pk").first()
        unpublished = bool(last_attempt and (last_attempt.result or {}).get(UNPUBLISHED_CHECKOUT_KEY))
        return not self.recorded_by_hand() and not unpublished

    def recorded_by_hand(self) -> bool:
        last_attempt = self.attempts.effective().order_by("-pk").first()
        return bool(last_attempt and (last_attempt.result or {}).get("recording_source") == "hand")

    def _needs_user_input_followup_pending(self) -> bool:
        """True iff this task was *held* for human input.

        The agent returned ``needs_user_input`` so ``_advance_ticket``
        deliberately did NOT fire the FSM transition and scheduled an
        interactive followup instead. The replay sweep
        (``replay_orphaned_transitions``) takes this task as
        latest-per-ticket and would otherwise force-advance the ticket
        past a phase the agent said it could not finish, orphaning the
        followup. The suppression therefore belongs on the *shared*
        transition path, not only the live ``complete()`` chain.
        """
        return self._last_attempt_needs_user_input()

    def _advance_reviewer_ticket(self, ticket: Ticket) -> bool:
        if not _complete_reviewer_task_transition(self, ticket):
            return False
        ticket.save()
        return True

    def _apply_phase_transition(self) -> bool:
        """Fire the FSM transition this task's phase implies, if its guard holds.

        The single phase→state advance path, shared by the live
        ``complete()`` chain and the ``replay_orphaned_transitions``
        boot/tick recovery sweep — there is exactly ONE place that
        maps a completed phase to an FSM transition, so replay can never
        skip a lifecycle gate the live path enforces. Every branch is
        guarded by both ``phase`` *and* the required ``ticket.state``
        (gate-integrity): a ``shipping`` task whose ticket never went
        through code→test→review finds no matching guard and no-ops, so a
        ticket can never reach a state it did not earn. The guards also
        make the call idempotent — once the ticket has advanced, a repeat
        call (a parallel child task) finds the state mismatch and no-ops.
        ``mark_reviewed_externally`` is the one exception, by design: it
        accepts its own target so a re-review at a moved head SHA can
        re-stamp the reviewed-at record, which is why the replay sweep
        drops terminal tickets rather than leaning on this guard.

        A task held for human input never fires its transition
        here — the agent said it could not finish this phase, so neither
        the live ``complete()`` chain nor the replay sweep may advance
        the ticket past it. Enforced on this shared path so the gate is
        not bypassable by any caller of ``_apply_phase_transition``.
        A ticket under a recorded wait is not advanced either: the replay
        sweep fires the transition once the wait expires.

        Returns ``True`` iff a transition fired (used by the replay sweep
        to count recovered tickets).
        """
        if self._needs_user_input_followup_pending():
            return False
        # Normalize once, mirroring _record_phase_visit() — a task whose
        # phase is a short verb ("review"/"code"/...) must advance the
        # FSM too, not just record the session visit. Raw
        # comparison silently desynced ticket.state from visited_phases.
        phase = normalize_phase(self.phase)
        # Mirror the FSM source list of mark_reviewed_externally() — guarding
        # only on ``role == REVIEWER`` is not enough: the
        # orphan sweep can complete a second reviewing task on a ticket that
        # already advanced to REVIEW_DELIVERED (or any other terminal state), and an
        # unconditional FSM call then raises TransitionNotAllowed and crashes
        # the loop tick. Sibling branches below all guard on ``ticket.state``;
        # this branch must too. The source set is DERIVED from the transition
        # declaration (not hand-enumerated) so it can never drift.
        mark_reviewed_externally_source_states = transition_source_states("mark_reviewed_externally")
        # The state read + guard + FSM advance all happen inside ONE atomic block with the ticket
        # re-read under ``select_for_update``. The row lock makes two concurrent completions
        # serialize: the second's re-read sees the first's committed state, its guard no longer
        # matches, and it no-ops — closing the read-then-transition double-fire window (two schedule_*
        # tasks + two Sessions). Read OUTSIDE the atomic, both completions could see the same stale
        # state and both fire.
        with transaction.atomic():
            ticket = Ticket.objects.select_for_update().get(pk=self.ticket_id)
            if (
                (phase == "planning" and ticket.is_conversation())
                or non_work_item_refusal(ticket, phase=phase) is not None
                or ticket.active_wait() is not None
            ):
                return False
            if (
                phase == "reviewing"
                and ticket.role == Ticket.Role.REVIEWER
                and ticket.state in mark_reviewed_externally_source_states
            ):
                return self._advance_reviewer_ticket(ticket)
            if (advance := _PHASE_ADVANCES.get(phase)) is not None:
                return advance(self, ticket)
            escalate_unmatched_phase_transition(self, phase=phase, ticket=ticket)
            return False

    @property
    def advances_a_ticket(self) -> bool:
        return normalize_phase(self.phase) in _PHASE_ADVANCES

    def _record_phase_visit(self) -> None:
        """Record this task's phase on its session as completion happens.

        Couples the FSM to the work: finishing a phase task *is* the phase
        visit, so the shipping gate's single source of truth
        (``Session.visited_phases``) is fed by the loop path without a
        separate ``lifecycle visit-phase`` CLI call. The phase is normalized
        so the loop path and the CLI path write the same canonical token.
        """
        if not self.phase:
            return
        # Resolve a guaranteed-non-empty attribution identity,
        # symmetric with the CLI path — a blank Session.agent_id must not
        # silently drop the maker attribution here either.
        self.session.visit_phase(
            normalize_phase(self.phase),
            agent_id=self.session.recording_identity(),
        )

    def _last_attempt_needs_user_input(self) -> bool:
        last = self.attempts.effective().order_by("-pk").first()
        return bool(last and isinstance(last.result, dict) and last.result.get("needs_user_input"))

    def fail(self, *, reason: str, by_holder: bool) -> None:
        """Land this task FAILED with a NAMED cause, releasing occupancy per *by_holder*.

        A thin delegate, mirroring :meth:`fail_claimed` — the full contract (why *reason*
        and *by_holder* are both required, and the self- vs third-party occupancy split)
        lives on :func:`teatree.core.models.task_claim.fail`'s docstring.
        """
        _fail_task(self, reason=reason, by_holder=by_holder)

    def fail_claimed(self, *, reason: str) -> None:
        _fail_claimed_task(self, reason=reason)

    def reopen(self) -> bool:
        return reopen_phase_task(self)

    def park(self, *, not_before: datetime) -> None:
        """Return this task to the queue PENDING, gated until *not_before*.

        The park-not-fail alternative to :meth:`fail`: a usage-window limit is NOT a task
        failure, so the task stays in flight (PENDING) rather than terminal FAILED. The
        claim path skips it while ``not_before`` is in the future, so it does not
        re-dispatch into the same exhausted window; ``usage_window_recovery`` releases it
        once the window re-arms. The park reason is recorded by the caller on the parked
        ``TaskAttempt`` (the ``limit_parked:`` marker), not stored on the task.
        """
        self.status = self.Status.PENDING
        self.not_before = not_before
        self.session_continuation = self.continuation_on_requeue()
        self.clear_claim()
        self.save(
            update_fields=[
                "status",
                "not_before",
                "session_continuation",
                *CLAIM_FIELDS,
            ],
        )

    def continuation_on_requeue(self) -> str:
        return continuation_on_requeue(self)

    def complete_with_attempt(
        self,
        *,
        artifact_path: str = "",
        exit_code: int = 0,
        error: str = "",
        result: dict[str, object] | None = None,
        usage_unknown: bool = False,
    ) -> "TaskAttempt":
        """Record a terminal attempt for a run this layer cannot read spend off.

        *usage_unknown* is for the crash catches ONLY: an exception that ESCAPED the
        drive leaves no result message, and core cannot import the agent layer to parse
        one, so tokens already billed are genuinely unreadable here. Every other caller
        reaches this having billed nothing, which the default ``False`` says.
        """
        return _complete_with_attempt(self, AttemptInput(artifact_path, exit_code, error, result, usage_unknown))

    def spawn_child_tasks(self, repos: list[str], *, phase: str = "") -> list["Task"]:
        """Create one child task per repo for parallel execution.

        Each child task inherits the ticket and session from the parent.
        The parent can wait for all children by querying ``child_tasks``. An implementing
        phase on a ticket with no plan decision raises ``NoPlanArtifactError`` and spawns nothing.
        """
        refuse_coordinating_mint(phase or self.phase)
        refuse_non_work_item_mint(self.ticket, phase=phase or self.phase)
        refuse_unplanned_mint(self.ticket, phase=phase or self.phase, task=self)
        refuse_unapproved_start(self.ticket, phase=phase or self.phase)
        children = []
        for repo in repos:
            child = Task.objects.create(
                ticket=self.ticket,
                session=self.session,
                phase=phase or self.phase,
                execution_reason=f"Repo: {repo}",
                parent_task=self,
            )
            children.append(child)
        return children

    def phase_iteration_count(self) -> int:
        """How many executed work iterations this ticket-phase has recorded."""
        from teatree.core.models.task_repair_queries import phase_attempts

        return len(phase_attempts(self))

    def check_requeue_allowed(self, *, displaced: bool = False) -> None:
        """Raise if this ticket-phase may NOT be re-queued; escalate on a stall.

        Delegates to :func:`teatree.core.models.task_repair.check_requeue_allowed`
        (split out for the module-health cap): a phase at the iteration cap raises
        ``MaxIterationsExceeded`` unless *displaced*; two identical failure fingerprints
        raise ``IterationStalled`` with the facts used by recovery notices.
        """
        from teatree.core.models.task_repair import check_requeue_allowed

        check_requeue_allowed(self, displaced=displaced)

    def clear_claim(self) -> None:
        for field, released in RELEASED_CLAIM.items():
            setattr(self, field, released)
