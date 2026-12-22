import datetime as dt
import logging
import time
from functools import partial
from typing import TYPE_CHECKING, TypedDict, cast

from django.db import transaction
from django.tasks import task
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.admission.dispatch_mask import (
    OwningLoop,
    TransitionResult,
    job_outstanding,
    task_admission_block_reason,
    ticket_transition,
)
from teatree.core.agent_admission import pending_lane_denial
from teatree.core.deterministic_phases import run_deterministic_phase
from teatree.core.factory.task_retirement import retire_irrelevant
from teatree.core.gates.critic_gate import enqueue_llm_critic, record_critic_findings
from teatree.core.intake.attachment_manifest import ticket_attachment_refusal
from teatree.core.intake.need_check_head import check_need, recheck_need_at_claim
from teatree.core.intake.ticket_wanted_park import park_if_not_wanted
from teatree.core.managers_task_claim import claim_when_admitted
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.errors import CriticGateError, InvalidTransitionError, SeatLostError
from teatree.core.models.external_delivery import under_external_delivery
from teatree.core.models.task_claim import HEARTBEAT_MATCHED_LEASE_SECONDS
from teatree.core.models.task_phase_disposition import record_stuck_transition_question
from teatree.core.models.trivial_plan_skip import is_trivial_plan_skip
from teatree.core.provision.failure_question import (
    NO_REPOSITORY_NAMED_YET,
    record_provision_failure_question,
    requeue_provision,
)
from teatree.core.sandbox_slot_wait import requeue_unseated
from teatree.task_queues import TEARDOWN_TASK_QUEUE
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from django.tasks import Task as DjangoTask

logger = logging.getLogger(__name__)

#: Grace before a RUNNING ``DBTaskResult`` with no live worker reads as stranded
#: rather than in flight. A killed worker leaves its row RUNNING with nothing to
#: move it — retention never deletes READY/RUNNING and every reaper is per-task-path
#: — so anything treating RUNNING as live needs a bound. Long enough to absorb a
#: worker restart, short enough that a crash cannot indefinitely convince a reader
#: that dead work is live. Shared by the doctor's stranded-headless probe and
#: :meth:`TeardownDispatch.outstanding_for`.
STRANDED_JOB_GRACE_SECONDS = 900


class TaskRunResult(TypedDict, total=False):
    """What one :func:`execute_task` run reports — an admission skip, a refusal, or an attempt."""

    skipped: str
    #: ``None`` while an attempt is recorded but unfinished — the column is nullable.
    exit_code: int | str | None
    unknown_overlay: str
    attempt_id: int
    result: RawAPIDict


def _not_admitted(task_id: int, reason: str) -> TaskRunResult:
    logger.info("Task %s not admitted (%s); left for the drain to re-admit", task_id, reason)
    TaskAttempt.objects.record_admission_hold(task_id, reason, release_seat=True)
    return {"skipped": reason}


def _run_agent(task_obj: Task, phase: str) -> TaskRunResult:
    import traceback

    from teatree.core.overlay_loader import get_overlay_for_ticket

    try:
        from teatree.core.agent_runner import get_agent_runner

        overlay = get_overlay_for_ticket(task_obj.ticket)
        attempt = get_agent_runner()(
            task_obj,
            phase=phase,
            overlay_skill_metadata=overlay.get_skill_metadata(),
        )
    except SeatLostError as lost:
        return {"skipped": requeue_unseated(task_obj, lost)}
    except Exception as exc:
        error = traceback.format_exc()
        # Surface the ``claude`` CLI subprocess stderr. The claude-agent-sdk
        # ``ProcessError`` stringifies to "Check stderr output for details" and carries
        # the real cause on its ``.stderr`` attribute, without which a headless
        # subprocess failure cannot be diagnosed. Fold it into the recorded attempt and
        # the worker log.
        subprocess_stderr = getattr(exc, "stderr", None) or getattr(getattr(exc, "__cause__", None), "stderr", None)
        if subprocess_stderr:
            logger.exception("Task %s headless subprocess stderr:\n%s", task_obj.pk, subprocess_stderr)
            if subprocess_stderr not in error:
                error = f"{error}\n--- claude subprocess stderr ---\n{subprocess_stderr}"
        task_obj.complete_with_attempt(exit_code=1, error=error, usage_unknown=True)
        raise
    else:
        return {"attempt_id": attempt.pk, "exit_code": attempt.exit_code, "result": attempt.result}


def _ended_without_an_agent(task_obj: Task) -> TaskRunResult | None:
    # Poison-pill guard: an overlay that no longer resolves crashes ``get_overlay_for_ticket`` on every drain.
    # Fail the task permanently here — a recorded FAILED attempt the operator can inspect — instead of raising an
    # exception that re-fires next tick. The caller's claim already made this worker the owner.
    if not task_obj.ticket.has_dispatchable_overlay():
        reason = f"unknown overlay {task_obj.ticket.overlay!r}: ticket {task_obj.ticket_id} cannot be dispatched"
        logger.warning("Task %s: %s", task_obj.pk, reason)
        task_obj.complete_with_attempt(exit_code=1, error=reason, result={"unknown_overlay": reason})
        return {"exit_code": 1, "unknown_overlay": reason}

    # A non-agentic phase runs its own implementation, not a generic ticket-work
    # brief its least-privilege toolset cannot satisfy. Shared with the
    # ``work-next`` lane so the two entry points cannot drift.
    if (deterministic := run_deterministic_phase(task_obj)) is not None:
        return cast("TaskRunResult", dict(deterministic))
    return None


@task()
def execute_task(task_id: int, phase: str) -> TaskRunResult:
    # A job enqueued before the factory froze must not run; the row stays as found.
    if blocked := task_admission_block_reason(task_id, owner_message=is_coordinating(phase)):
        return _not_admitted(task_id, f"admission blocked: {blocked}")

    task_obj = Task.objects.get(pk=task_id)
    if denied := pending_lane_denial(task_obj):
        return _not_admitted(task_id, denied)

    if recheck_need_at_claim(task_obj) and (not_wanted := park_if_not_wanted(task_obj.ticket)) is not None:
        retire_irrelevant(task_obj, cause=not_wanted)
        return {"skipped": not_wanted}

    # The atomic claim is the sole PER-ROW admission decision. Win the compare-and-swap
    # BEFORE any work runs — including the poison-pill and routing failure paths — so a
    # re-delivered COMPLETED/FAILED task, or one a live rival already holds, is a
    # successful no-op instead of a second billed execution on the same row (the
    # duplicate mechanism: two DBTaskResult jobs for one Task, or a
    # redelivered terminal job, both executing in full). ``claim`` raises
    # ``InvalidTransitionError`` when the row is terminal or held under a live lease.
    # The heartbeat-matched lease means a starved first heartbeat cannot let the initial
    # 300s window lapse and re-queue this live task (HEARTBEAT_MATCHED_LEASE_SECONDS).
    try:
        refusal = claim_when_admitted(
            partial(task_obj.claim, claimed_by="task-worker", lease_seconds=HEARTBEAT_MATCHED_LEASE_SECONDS),
            task=task_obj,
        )
    except InvalidTransitionError as exc:
        logger.info("Task %s not admitted (%s); skipping — claim is the sole admission decision", task_obj.pk, exc)
        refusal = f"not claimable: {exc}"

    if refusal:
        return _not_admitted(task_id, refusal)

    if (ended := _ended_without_an_agent(task_obj)) is not None:
        return ended
    return _run_agent(task_obj, phase)


def drain_queue_body() -> dict[str, list[int]]:
    """Fail poison rows, then run the admission walk (the safety net behind the post_save walk).

    A task whose ticket names a non-empty unknown overlay is failed permanently
    rather than re-enqueued: re-enqueuing it would crash
    ``execute_task`` on every tick forever — the poison pill this drain must not
    keep feeding. A blank overlay is the ambient single-overlay default and stays
    dispatchable.

    This is the plain body shared by the ``@task drain_queue`` (the default-queue
    safety net) and the loops-queue maintenance chain
    (:func:`teatree.loops.timer_reconciler.drain_chain`) that schedules it, so the
    two call sites can never drift.

    A frozen factory withholds live rows like a governor DENY; poison rows still fail,
    since that is cleanup, not paid work.
    """
    from teatree.core.task_dispatch import admit_waiting_tasks

    failed_unknown_overlay: list[int] = []
    for task_obj in Task.objects.waiting_for_admission().only("pk", "phase", "ticket__role", "ticket__overlay"):
        if task_obj.ticket.has_dispatchable_overlay():
            continue
        reason = f"unknown overlay {task_obj.ticket.overlay!r}: ticket {task_obj.ticket_id} cannot be dispatched"
        logger.warning("Drain: failing task %s permanently — %s", task_obj.pk, reason)
        with transaction.atomic():
            try:
                task_obj.claim(claimed_by="drain-poison", cleanup_unknown_overlay=True)
            except InvalidTransitionError:
                continue
            task_obj.complete_with_attempt(exit_code=1, error=reason, result={"unknown_overlay": reason})
        failed_unknown_overlay.append(task_obj.pk)
    return {"enqueued": admit_waiting_tasks(at="queue drain"), "failed_unknown_overlay": failed_unknown_overlay}


@task()
def drain_queue() -> dict[str, list[int]]:
    """The default-queue ``@task`` wrapper around :func:`drain_queue_body`."""
    return drain_queue_body()


@task()
def sync_followup() -> dict[str, int | list[str] | list[dict[str, int | str]]]:
    from teatree.core.sync import sync_followup as _sync

    result = _sync()
    return {
        "prs_found": result.prs_found,
        "tickets_created": result.tickets_created,
        "tickets_would_create": result.tickets_would_create,
        "tickets_updated": result.tickets_updated,
        "errors": result.errors,
        "conflicted_mrs": [c.to_dict() for c in result.conflicted_mrs],
    }


@task()
def refresh_followup_snapshot() -> dict[str, int]:
    return {
        "tickets": Ticket.objects.count(),
        "tasks": Task.objects.count(),
        "open_tasks": Task.objects.exclude(status=Task.Status.COMPLETED).count(),
    }


@task()
@ticket_transition(OwningLoop.SHIP, state=Ticket.State.RETRO_RECORDED)
def execute_retrospect(ticket_id: int) -> TransitionResult:
    """Stamp the retro-phase marker for a ticket in the RETRO_RECORDED state.

    Idempotency: the worker takes a row lock and re-checks state before running.
    At-least-once delivery from django-tasks means this can fire more than once
    for the same transition — a lost update or a redelivered job must be safe.

    On success, advances ``RETRO_RECORDED → DELIVERED`` via ``mark_delivered()``.

    ``RetroPhaseMarker.run()`` runs OUTSIDE the FSM-advance transaction (shape, mirroring ``execute_ship``): a
    short atomic state-check, the runner as
    a top-level operation, then a short atomic re-check + ``mark_delivered``. The
    marker is durable evidence that the retro phase was reached, so it must
    outlive a refused delivery — inside the advance atomic its ``merge_extra``
    would be a savepoint the ``CriticGateError`` below unwinds, losing the
    evidence the same way the rolled-back ``CriticFinding`` rows are lost.

    When the critic gate blocks (enforcing mode), it raises
    ``CriticGateError`` from inside the advance atomic, rolling back the
    ``CriticFinding`` and critic-dispatch rows it just wrote. We re-record and
    re-dispatch on a FRESH transaction
    (a sibling of the rolled-back delivery atomic, so they survive) before
    reporting the refusal — the operator sees the very findings the block tells
    them to resolve.
    """
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
        if ticket.state != Ticket.State.RETRO_RECORDED:
            logger.info(
                "execute_retrospect skipped for ticket %s: state=%s (not RETRO_RECORDED)",
                ticket_id,
                ticket.state,
            )
            return {"ticket_id": ticket_id, "skipped": True, "state": str(ticket.state)}

    from teatree.core.runners import RetroPhaseMarker

    result = RetroPhaseMarker(ticket).run()
    if not result.ok:
        logger.warning("Retro failed for ticket %s: %s", ticket_id, result.detail)
        return {"ticket_id": ticket_id, "ok": False, "detail": result.detail}

    try:
        with transaction.atomic():
            ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
            if ticket.state != Ticket.State.RETRO_RECORDED:
                logger.info(
                    "execute_retrospect FSM advance skipped for ticket %s: state=%s (already delivered)",
                    ticket_id,
                    ticket.state,
                )
                return {"ticket_id": ticket_id, "ok": True, "detail": result.detail}
            ticket.mark_delivered()
            ticket.save()
    except CriticGateError as exc:
        _persist_critic_block(ticket_id, exc)
        return {"ticket_id": ticket_id, "ok": False, "detail": str(exc)}
    except InvalidTransitionError as exc:
        record_stuck_transition_question(None, phase="retro", ticket=Ticket.objects.get(pk=ticket_id), refusal=str(exc))
        return {"ticket_id": ticket_id, "ok": False, "detail": str(exc)}

    _close_the_issue_the_merge_left_open(ticket)
    return {"ticket_id": ticket_id, "ok": True, "detail": result.detail}


def _close_the_issue_the_merge_left_open(ticket: Ticket) -> None:
    """After the delivery committed, so a forge that does not answer never undoes it."""
    from teatree.core.merge.delivered_issue_close import close_delivered_issue

    try:
        close_delivered_issue(ticket)
    except Exception:
        logger.exception("Closing the issue of delivered ticket %s failed", ticket.pk)


def _persist_critic_block(ticket_id: int, exc: "CriticGateError") -> None:
    """Re-record findings and dispatch the critic after the delivery rollback.

    Runs after the delivery atomic has rolled back, so the rows persist despite the
    block. Best-effort: a recording failure must not mask the original refusal.
    """
    try:
        with transaction.atomic():
            ticket = Ticket.objects.get(pk=ticket_id)
            record_critic_findings(ticket, exc.specs)
        enqueue_llm_critic(ticket)
    except Exception as recording_error:  # noqa: BLE001 — never mask the delivery refusal with a recording failure.
        logger.warning("critic block finding re-record failed for ticket %s: %s", ticket_id, recording_error)


@task(queue_name=TEARDOWN_TASK_QUEUE)
@ticket_transition()
def execute_teardown(ticket_id: int, *, fsm_terminal: bool = True) -> TransitionResult:
    """Tear down worktrees for a terminal-state ticket via the analyze-then-wipe reaper.

    Idempotency: the worker takes a row lock and re-checks state before running; django-tasks delivers
    at least once, so a lost update or a redelivered job for the same transition must be safe.

    Runs for any ticket in ``Ticket.finished_states()`` (MERGED / RETRO_RECORDED / DELIVERED /
    REVIEW_DELIVERED / IGNORED — PR_OPENED is excluded because its PR is still open), so an abandoned, delivered,
    or merged ticket purges its worktrees the moment it is done, not only the merge
    paths. Teardown is best-effort: per-worktree errors are reported in the result
    detail but do not advance the ticket. The ticket stays in its terminal state
    until the operator either fixes the underlying issue and re-enqueues, or moves
    on once the residual state is acceptable.

    There is no force-bypass: :class:`WorktreeTeardown` routes every
    worktree through the analyze-before-wipe reaper, which proves each unpushed
    commit and uncommitted change redundant before wiping. A squash-merge that
    landed a new SHA and deleted the source ref is proven redundant by patch-id and
    wiped; a branch with genuinely-unsynced work (an async ship that never drained)
    is KEPT and surfaced, never force-destroyed.

    ``WorktreeTeardown.run()`` (docker down + DB drop + git worktree removal —
    potentially minutes) runs OUTSIDE the state-check transaction:
    a short atomic guard, then the executor as a top-level operation. Teardown
    does not advance the ticket (it stays MERGED), so there is no advance atomic.
    Running the reaper inside the ``select_for_update`` atomic held the ticket
    row lock and an open transaction for the whole run, stalling its other
    writers until the idle-in-transaction timeout.
    """
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
        if ticket.state not in Ticket.finished_states():
            logger.info(
                "execute_teardown skipped for ticket %s: state=%s (not a terminal state)",
                ticket_id,
                ticket.state,
            )
            return {"ticket_id": ticket_id, "skipped": True, "state": str(ticket.state)}

    from teatree.core.runners import WorktreeTeardown

    result = WorktreeTeardown(ticket, fsm_terminal=fsm_terminal).run()
    if not result.ok:
        logger.warning("Teardown reported errors for ticket %s: %s", ticket_id, result.detail)
        return {"ticket_id": ticket_id, "ok": False, "detail": result.detail}

    return {"ticket_id": ticket_id, "ok": True, "detail": result.detail}


class TeardownDispatch:
    """The teardown enqueue seam — one idempotent front door to :func:`execute_teardown`.

    The task body above says what a teardown DOES; this says whether to queue one.
    Teardown is safe to repeat, but every repetition leaves a durable ``DBTaskResult``
    row for work that is already queued. A write meaning "this work is scheduled" has to
    be idempotent in its SIDE EFFECTS, not only in the state it converges to, so both
    callers — the FSM's terminal-state ``on_commit`` receiver and the operator backlog
    drain — go through :meth:`enqueue_once` rather than carrying a guard each.
    """

    #: Bound from the real task, so the queue read still finds the rows a test's
    #: patched ``execute_teardown`` stand-in would not know its own path for.
    TASK_PATH = execute_teardown.module_path
    #: Teardowns one drain queues, however long the backlog; the next pass takes the rest.
    DRAIN_BATCH_LIMIT = 10
    #: A teardown that finished is not re-queued by the drain for this long: a refusal rarely clears within hours.
    RETRY_COOLDOWN = dt.timedelta(hours=6)
    PRESSURE_RETRY_COOLDOWN = dt.timedelta(hours=1)
    #: Under disk pressure the drain has no batch; this bounds one pass of short enqueue writes.
    PRESSURE_BUDGET_SECONDS = 5.0

    @staticmethod
    def outstanding_for(ticket_id: int) -> bool:
        """RUNNING counts only within the stranded grace, so a worker killed mid-teardown never blocks the next one."""
        grace = dt.timedelta(seconds=STRANDED_JOB_GRACE_SECONDS)
        return job_outstanding(TeardownDispatch.TASK_PATH, int(ticket_id), running_since=timezone.now() - grace)

    @staticmethod
    def enqueue_once(ticket_id: int, *, executor: "DjangoTask | None" = None, fsm_terminal: bool = True) -> bool:
        """Queue :func:`execute_teardown` for *ticket_id* unless one is already outstanding.

        Returns whether this call minted a job.

        *executor* lets a caller that defers the enqueue past its own frame — the FSM's
        ``transaction.on_commit`` receiver — bind ``execute_teardown`` while it is still
        in scope and hand the task in, exactly as that receiver's sibling transition
        workers do. Omitting it resolves the module attribute now. ``fsm_terminal=False`` is the
        drain's: the queued job then keeps the busy-ticket and recent-commit liveness checks.

        Deliberately NOT deduplicated against a finished or stranded job (see
        :meth:`outstanding_for`), and suppression logs at INFO rather than DEBUG:
        "the teardown you asked for was not queued" is the one outcome an operator
        running the drain needs to see, and DEBUG is invisible by default.
        """
        if TeardownDispatch.outstanding_for(ticket_id):
            logger.info("teardown already outstanding for ticket %s — not queuing another", ticket_id)
            return False
        kwargs = {} if fsm_terminal else {"fsm_terminal": False}
        (executor if executor is not None else execute_teardown).enqueue(int(ticket_id), **kwargs)
        return True

    @classmethod
    def _recently_finished(cls, *, under_disk_pressure: bool) -> set[int]:
        since = timezone.now() - (cls.PRESSURE_RETRY_COOLDOWN if under_disk_pressure else cls.RETRY_COOLDOWN)
        rows = DBTaskResult.objects.finished().filter(task_path=TeardownDispatch.TASK_PATH, finished_at__gte=since)
        return {int(pk) for pk in rows.values_list("args_kwargs__args__0", flat=True) if pk is not None}

    @staticmethod
    def drain_terminal_backlog(*, under_disk_pressure: bool = False) -> list[int]:
        """One-shot drain: queue teardown for terminal tickets still holding worktrees, one batch at a time.

        The operational catch-up for tickets whose worktrees outlived their terminal
        state. Safe to re-run: ``execute_teardown`` re-checks state, the reaper keeps
        any unsynced work, and the enqueue itself deduplicates against an outstanding
        job, so repeating the drain does not repeat the queue rows. The loss-free
        artifact sweep calls it on its cadence (:mod:`teatree.loop.mechanical_artifacts`).

        A ticket whose teardown finished within :attr:`RETRY_COOLDOWN` is skipped (the reaper
        keeps what it cannot prove redundant, so it would re-run the whole ladder every pass), and
        at most :attr:`DRAIN_BATCH_LIMIT` are queued per call; the rest follow on later passes.

        *under_disk_pressure* lifts the batch and cools for :attr:`PRESSURE_RETRY_COOLDOWN` only, until
        :attr:`PRESSURE_BUDGET_SECONDS` runs out. The reaper's own keep rules are unchanged.

        Returns the ticket pks this call actually queued; :meth:`backlog` then names what it left.
        """
        deadline = time.monotonic() + TeardownDispatch.PRESSURE_BUDGET_SECONDS
        queued: list[int] = []
        for ticket_id in TeardownDispatch.backlog(under_disk_pressure=under_disk_pressure):
            if under_disk_pressure and time.monotonic() >= deadline:
                break
            if not under_disk_pressure and len(queued) == TeardownDispatch.DRAIN_BATCH_LIMIT:
                break
            if TeardownDispatch.enqueue_once(ticket_id, fsm_terminal=False):
                queued.append(ticket_id)
        return queued

    @staticmethod
    def backlog(*, under_disk_pressure: bool = False) -> list[int]:
        """Terminal tickets still holding worktrees whose teardown is neither outstanding nor cooling down."""
        cooling = TeardownDispatch._recently_finished(under_disk_pressure=under_disk_pressure)
        finished = Ticket.objects.filter(state__in=Ticket.finished_states(), worktrees__isnull=False).distinct()
        pks = finished.order_by("pk").values_list("pk", flat=True)
        return [int(pk) for pk in pks if pk not in cooling and not TeardownDispatch.outstanding_for(pk)]


@task()
@ticket_transition(OwningLoop.DISPATCH, state=Ticket.State.WORK_STARTED)
def execute_provision(ticket_id: int, attempt: int = 0) -> TransitionResult:
    """Provision worktrees for a WORK_STARTED ticket and schedule the planning task.

    Idempotency: the worker takes a row lock and re-checks state before running.
    At-least-once delivery from django-tasks means this can fire more than once
    for the same transition — a lost update or a redelivered job must be safe.

    On success, the runner has materialised every git worktree; we then bake the
    intake landscape survey into a durable ``LandscapeArtifact`` so the
    planner consumes the survey the intake FSM step produced rather than
    re-deriving it (best-effort — a gather failure never blocks the FSM), and call
    ``schedule_planning()`` so the FSM proceeds toward CODED — unless the unit
    is under active external delivery, in which case the auto-planner is
    skipped (a hand-dispatched delivery agent implements directly with no
    planning phase, so the planner would be orphaned), or the unit carries the
    lightweight trivial-skip marker (a trivial mechanical edit the operator
    explicitly opted out of planning, mirroring the external-delivery skip). The
    loop's own autonomous FSM never stamps either marker, so its flow is
    unchanged.

    A ticket that names no repository yet checks nothing out and goes on to planning,
    whose agent names them (:mod:`teatree.core.intake.ticket_repos`). A failure the runner marks
    retryable (a remote could not be read) re-enqueues itself as *attempt* + 1 on
    ``PROVISION_RETRY_DELAYS`` and asks the owner only once that budget is spent. A ticket
    with no repo and no forge issue (a repair ticket, a synthetic key, a PR url) is skipped.

    ``WorktreeProvisioner.run()`` (git clone / worktree materialise / DB import —
    potentially minutes) runs OUTSIDE the FSM-advance transaction (shape,
    mirroring ``execute_ship``): a short atomic state-check, the executor as a
    top-level operation, then a short atomic re-check + ``schedule_planning``.
    Running the provisioner inside the ``select_for_update`` atomic held the
    ticket row lock and an open transaction for the whole run, stalling its
    other writers until the idle-in-transaction timeout.
    """
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
        if ticket.state != Ticket.State.WORK_STARTED or not ticket.has_checkout_source:
            logger.info(
                "execute_provision skipped for ticket %s: state=%s, has_checkout_source=%s",
                ticket_id,
                ticket.state,
                ticket.has_checkout_source,
            )
            return {"ticket_id": ticket_id, "skipped": True, "state": str(ticket.state)}

    detail = NO_REPOSITORY_NAMED_YET
    if ticket.repos:
        from teatree.core.runners import WorktreeProvisioner

        result = WorktreeProvisioner(ticket).run()
        if not result.ok:
            logger.warning("Provision failed for ticket %s: %s", ticket_id, result.detail)
            if result.retryable and requeue_provision(execute_provision, ticket_id, attempt):
                return {"ticket_id": ticket_id, "ok": False, "detail": f"{result.detail}; retry {attempt + 1} queued"}
            record_provision_failure_question(ticket, result.detail)
            return {"ticket_id": ticket_id, "ok": False, "detail": result.detail}
        detail = result.detail

    from teatree.core.intake.landscape_persist import persist_intake_landscape

    persist_intake_landscape(ticket)
    check_need(ticket)

    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
        if ticket.state != Ticket.State.WORK_STARTED:
            logger.info(
                "execute_provision FSM advance skipped for ticket %s: state=%s (already advanced, not WORK_STARTED)",
                ticket_id,
                ticket.state,
            )
            return {"ticket_id": ticket_id, "ok": True, "detail": detail}

        if under_external_delivery(ticket):
            logger.info("Ticket %s under external delivery; skipping auto-planner", ticket_id)
        elif (not_wanted := park_if_not_wanted(ticket)) is not None:
            detail = not_wanted
        elif is_trivial_plan_skip(ticket):
            logger.info("Ticket %s marked trivial; skipping auto-planner (plan-gate carve-out)", ticket_id)
        else:
            refusal = ticket_attachment_refusal(ticket)
            if refusal is not None:
                # Attachments un-fetched: hold at WORK_STARTED (like the delivery /
                # trivial skips, but transient). Record a deduped DeferredQuestion
                # so the hold is a SURFACED escalation, not a silent freeze behind
                # a gate that reports ok. Running `ticket attachments --fetch`
                # re-enqueues execute_provision, which re-checks and hands off.
                logger.warning("Ticket %s intake held pending attachments: %s", ticket_id, refusal)
                _record_attachment_hold_question(ticket, refusal)
                return {"ticket_id": ticket_id, "ok": True, "detail": refusal}
            ticket.schedule_planning()

    return {"ticket_id": ticket_id, "ok": True, "detail": detail}


def _record_attachment_hold_question(ticket: Ticket, refusal: str) -> None:
    """Surface an attachment-gate hold as a durable, deduped ``DeferredQuestion``.

    The intake gate holds a ticket at WORK_STARTED when referenced attachments are
    un-fetched. Without an escalation the ticket silently freezes behind a gate
    that returns ``ok=True``. Deduped per ticket on ``dedupe_marker`` so a
    redelivered/re-run provision collapses to one queued question.
    """
    from teatree.core.models.deferred_question import DeferredQuestion

    where = ticket.issue_url or f"ticket {ticket.pk}"
    question = (
        f"Intake held on {where}: referenced attachments are not fetched and intake could not fetch them, so "
        f"the ticket cannot start planning. {refusal} Settle each cause, then run that command, or ignore the ticket?"
    )
    DeferredQuestion.record(question, dedupe_marker=f"attachment-hold:{ticket.pk}")


@task()
@ticket_transition(OwningLoop.SHIP, state=Ticket.State.PR_OPENED)
def execute_ship(ticket_id: int) -> TransitionResult:
    """Push the worktree branch and open the pull request for a PR_OPENED ticket.

    Idempotency: the worker takes a row lock and re-checks state before running.
    At-least-once delivery from django-tasks means this can fire more than once
    for the same transition — a lost update or a redelivered job must be safe.

    On success, ``release_opened_mr()`` queues the self-review note once the e2e gate allows
    it and requests the review once it is recorded on every open MR, without repeating ``ship()`` gates.

    ``ShipExecutor.run()`` runs OUTSIDE the FSM-advance transaction:
    it calls ``host.create_pr()``, whose live forge PR is an external side
    effect no rollback can undo. Run as a top-level operation, the executor's
    own ``merge_extra`` records the PR url in its own committed transaction
    the instant ``create_pr`` returns, so a later rollback of the FSM advance
    cannot strand the PR. A redelivered job then finds the recorded url and
    adopts it (``adopt_recorded_pr_url``) instead of
    re-calling ``create_pr`` and hitting a 409.
    """
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
        if ticket.state != Ticket.State.PR_OPENED:
            logger.info(
                "execute_ship skipped for ticket %s: state=%s (not PR_OPENED)",
                ticket_id,
                ticket.state,
            )
            return {"ticket_id": ticket_id, "skipped": True, "state": str(ticket.state)}

    from teatree.core.runners import ShipExecutor, take_back_when_refused

    result = ShipExecutor(ticket).run()
    if not result.ok:
        logger.warning("Ship failed for ticket %s: %s", ticket_id, result.detail)
        take_back_when_refused(ticket_id, result)
        return {"ticket_id": ticket_id, "ok": False, "detail": result.detail}

    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
        if ticket.state != Ticket.State.PR_OPENED:
            logger.info(
                "execute_ship FSM advance skipped for ticket %s: state=%s (PR already recorded, not PR_OPENED)",
                ticket_id,
                ticket.state,
            )
            return {"ticket_id": ticket_id, "ok": True, "detail": result.detail}
        ticket.release_opened_mr()
        ticket.save()

    return {"ticket_id": ticket_id, "ok": True, "detail": result.detail}
