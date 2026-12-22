import logging
from functools import partial

from django.db import transaction
from django.db.models.signals import post_save
from django.tasks import TaskResult, TaskResultStatus
from django.tasks import signals as task_signals
from django_fsm.signals import post_transition

from teatree.core import task_dispatch
from teatree.core.factory.task_retirement import retiring_now
from teatree.core.factory.task_retirement_signals import connect_task_retirement
from teatree.core.forge_url import PlaceholderRow
from teatree.core.issue_title import fill_ticket_description, needs_ticket_description
from teatree.core.merge.refusal_settlement import connect_merge_refusal_settlement
from teatree.core.merge.train_scan import UnknownOwnCar
from teatree.core.models.implemented_issue_marker import ImplementedIssueMarker
from teatree.core.models.loop import Loop
from teatree.core.models.loop_preset import Mode
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.models.worktree import Worktree
from teatree.core.models.worktree_occupancy import checkout_capacity_opened
from teatree.core.on_behalf_gate_recorded import (
    OnBehalfPostBlockedError,
    owner_voice_permitted,
    require_on_behalf_approval,
)
from teatree.core.on_behalf_post_receipt import PublishedPost, ReceiptActor, notify_user_on_behalf_post
from teatree.core.reaction_dispatch import get_reaction_publisher
from teatree.on_behalf_gate import OnBehalfContext

logger = logging.getLogger(__name__)

# Transition name -> the ``@task`` worker it enqueues, looked up and enqueued after
# commit by the post_transition receiver, so the state change and the queued work land
# atomically and the FSM body needs no import of ``teatree.core.tasks``. Teardown is NOT
# keyed here — it is keyed on the TARGET STATE (``_TERMINAL_TARGET_STATES``) so EVERY
# terminal transition purges, not just the two merge names.
_TICKET_TRANSITION_TASKS: dict[str, str] = {
    "start": "execute_provision",
    "ship": "execute_ship",
    "retrospect": "execute_retrospect",
}

_WORKTREE_TRANSITION_TASKS: dict[str, str] = {
    "provision": "execute_worktree_provision",
    "start_services": "execute_worktree_start",
    "verify": "execute_worktree_verify",
    "stop_services": "execute_worktree_stop",
    # teardown keeps db_name/extra on the row (they are the recovery pointers the
    # worker reads), so it enqueues through the shared receiver like every other
    # worktree transition — no pre-blank snapshot to carry.
    "teardown": "execute_worktree_teardown",
}

# The terminal target states that trigger completion-time side effects: freeing
# the issue-implementer marker AND purging the ticket's worktrees. Sourced from
# ``Ticket.marker_release_states()`` so the on-transition signals and the
# retroactive reconciler can never diverge on which states are terminal;
# the reapers' wider ``Ticket.finished_states()`` adds RETRO_RECORDED for the catch-up passes.
_TERMINAL_TARGET_STATES: frozenset[str] = Ticket.marker_release_states()


def _log_ticket_transition(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Ticket,
    name: str,
    source: str,
    target: str,
    **_kwargs: object,
) -> None:
    from teatree.core.models.transition import TicketTransition

    if source == target:
        # A state-preserving transition is not an audit event. Several transitions
        # list their own target in ``source`` so a re-run is safe (``mark_reviewed_externally``
        # re-stamps a moved head SHA and stays at REVIEW_DELIVERED), which makes them
        # idempotent in STATE but not in side effects — every re-run still fired this
        # receiver. A caller re-running one per pass therefore wrote one row per ticket
        # per pass forever: ``review_delivered → review_delivered`` rows swamp the table.
        # What such a re-run actually changed lives in ``extra`` and is
        # recorded there; the state edge is the only thing this table holds, and it
        # has none.
        return

    try:
        session = instance.sessions.order_by("-started_at").first()
        TicketTransition.objects.create(
            ticket=instance,
            session=session,
            from_state=source,
            to_state=target,
            triggered_by=name,
        )
    except Exception:
        logger.exception("Failed to record TicketTransition audit for ticket %s transition %s", instance.pk, name)


def _add_slack_reactions_on_transition(
    instance: Ticket,
    name: str,
    source: str,
    target: str,
    **_kwargs: object,
) -> None:
    """Post a Slack emoji reaction on the PR review message for this transition.

    A reaction on a review message needs recorded on-behalf approval. A
    state-preserving transition adds no emoji: repeating one would spend a
    single-use approval and re-send the receipt for an existing reaction.
    The FSM transition itself is never blocked.
    """
    from django.db import transaction

    def publish() -> None:
        if source == target:
            return
        gate_target = f"ticket:{instance.pk}"
        actor = _reaction_actor()
        try:
            publisher = get_reaction_publisher()
            if not publisher.has_transition_target(instance):
                return
            from contextlib import nullcontext

            from django.core.exceptions import ImproperlyConfigured

            from teatree.core.overlay_loader import get_all_overlays

            try:
                scopes = (overlay.reacting_for_ticket for overlay in get_all_overlays().values())
                reacting = next((hook for hook in scopes if hook is not None), None)
            except ImproperlyConfigured:
                reacting = None
            with reacting(instance) if reacting is not None else nullcontext():
                reacted = require_on_behalf_approval(
                    target=gate_target,
                    action=f"transition_reaction:{name}",
                    publish=lambda: publisher.add_reactions_for_transition(instance, name),
                    context=OnBehalfContext(own_mr=instance.role == instance.Role.AUTHOR),
                )
        except OnBehalfPostBlockedError as blocked:
            logger.info("Transition reaction for ticket %s (%s) gated: %s", instance.pk, name, blocked)
            return
        except Exception:
            # A failed react rolled back the consume+audit — the
            # approval survives for a retry; the FSM transition must never block.
            logger.exception("Failed to add Slack reactions for ticket %s transition %s", instance.pk, name)
            return
        if reacted:
            notify_user_on_behalf_post(
                post=PublishedPost(
                    target=gate_target,
                    action=f"transition_reaction:{name}",
                    destination=f"ticket:{instance.pk} review message",
                    artifact_url=instance.issue_url or gate_target,
                    summary=f"{name} transition reaction on ticket {instance.pk}",
                ),
                actor=actor,
            )

    transaction.on_commit(publish, robust=True)


def _reaction_actor() -> ReceiptActor:
    """Who a transition reaction is sent as: the Slack publisher picks its token by this same predicate."""
    return "owner" if owner_voice_permitted() else "bot"


def _add_approval_reaction_on_transition(
    instance: PullRequest,
    name: str,
    **_kwargs: object,
) -> None:
    """Close the approval bookkeeping once the ``APPROVED`` state commits.

    ``post_transition`` fires while the new state is still only in memory; the
    ``on_commit`` deferral keeps the state change and its effects landing together.
    """
    if name != "approve":
        return
    transaction.on_commit(lambda: _publish_approval_effects(instance))


def _publish_approval_effects(instance: PullRequest) -> None:
    # Close the reaction-driven loop — mark every ReviewAssignment row
    # for this MR as ``approved`` so the audit trail captures the full
    # reaction → review → approve cycle. Best-effort: a missing row or DB
    # outage must never block the FSM transition.
    try:
        from teatree.core.models import ReviewAssignment

        ReviewAssignment.approve_for_mr(mr_url=instance.url, overlay=instance.overlay)
    except Exception:
        logger.exception("Failed to mark ReviewAssignment approved for PR %s", instance.pk)


def _schedule_ticket_description(
    instance: Ticket | PullRequest,
    *,
    created: bool,
    update_fields: frozenset[str] | None = None,
    raw: bool = False,
    **_kwargs: object,
) -> None:
    """A committed ticket link supplies the title and description seen on owner cards."""
    if raw or not (created or update_fields is None or update_fields & {"issue_url", "ticket", "ticket_id", "url"}):
        return
    if isinstance(instance, PullRequest):
        ticket = instance.ticket
        if not PlaceholderRow.holds(ticket.issue_url):
            return
    else:
        ticket = instance
        if PlaceholderRow.holds(ticket.issue_url):
            return
    if needs_ticket_description(ticket):
        transaction.on_commit(partial(_fetch_and_stamp_issue_title, ticket.pk))


def _fetch_and_stamp_issue_title(ticket_pk: int) -> None:
    try:
        if ticket := Ticket.objects.filter(pk=ticket_pk).first():
            fill_ticket_description(ticket)
    except Exception:
        logger.exception("Failed to stamp forge description for ticket %s", ticket_pk)


def _quiet_new_loop_in_every_preset(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Loop,
    *,
    created: bool,
    **_kwargs: object,
) -> None:
    """A loop born after the presets were written starts OFF in all of them.

    Every creation path lands here — the install seed, the CLI, the Django admin — so no
    surface can introduce a loop that runs somewhere nobody chose.
    """
    if created:
        Mode.objects.backfill_loop(instance.name)


def _auto_enqueue_task(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Task,
    *,
    created: bool,
    **_kwargs: object,
) -> None:
    """Run the admission walk when a row starts waiting or reaches a terminal state and frees its seat.

    A task whose ticket names a non-empty unknown overlay triggers no walk:
    dispatching it would crash ``execute_task``
    — the drain safety-net fails such rows permanently instead. A blank overlay
    is the ambient single-overlay default and stays dispatchable.

    A usage-window-parked task (PENDING with a future ``not_before``) triggers none
    either. ``Task.park`` leaves the task PENDING, so this receiver would otherwise fire
    on the park's own save and re-arm the dispatch the park has just refused. A row
    inserted in a terminal state never held a seat. Retiring an unadmitted row also frees
    none.

    A failed walk never fails the save: the five-minute queue drain runs the same walk again.
    """
    if instance.status == Task.Status.PENDING:
        if instance.is_window_parked():
            logger.debug("Task %s is window-parked until %s — not re-enqueuing", instance.pk, instance.not_before)
            return
        if not instance.ticket.has_dispatchable_overlay():
            logger.warning("Skipping auto-enqueue of task %s: unknown overlay %r", instance.pk, instance.ticket.overlay)
            return
    elif created or instance.status not in Task.Status.terminal() or (retiring_now() and instance.admitted_at is None):
        return
    from teatree.core.task_dispatch import admit_waiting_tasks

    if instance.phase == "docs_refresh":
        transaction.on_commit(partial(admit_waiting_tasks, at="documentation refresh"), robust=True)
        return
    try:
        admit_waiting_tasks(at="auto-enqueue")
    except Exception:
        logger.exception("Admission walk after saving task %s failed; the queue drain retries it", instance.pk)


def _admit_after_a_handed_back_run(*, task_result: TaskResult, **_kwargs: object) -> None:
    """A run that hands its task back PENDING holds the task's one job until its row finishes, so walk then."""
    if not (
        task_result.task.module_path == task_dispatch.EXECUTE_TASK_PATH
        and task_result.status == TaskResultStatus.SUCCESSFUL
        and "skipped" not in task_result.return_value
        and Task.objects.filter(pk=task_result.args[0], status=Task.Status.PENDING).exists()
    ):
        return
    try:
        task_dispatch.admit_waiting_tasks(at="handed-back run finished")
    except Exception:
        logger.exception(
            "Admission walk after task %s's run finished failed; the queue drain retries it", task_result.args[0]
        )


def _admit_after_checkout_capacity(**_kwargs: object) -> None:
    transaction.on_commit(lambda: task_dispatch.admit_waiting_tasks(at="checkout capacity"), robust=True)


def _close_session_on_terminal_task(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Task,
    **_kwargs: object,
) -> None:
    """End a Session once the work it was minted for terminates.

    A session minted for a task ends when that task reaches COMPLETED/FAILED;
    ``Ticket.ensure_session`` ends a phase session no task holds. Riding ``post_save``
    covers ``complete()``, ``fail()``, ``complete_surfacing_advance_failure()`` and
    ``complete_with_attempt()`` at once, instead of sprinkling a close into each.

    ``close_if_idle`` keeps the session open while a sibling/child task on it is
    still active. Best-effort: a task write must never fail because its session
    could not be stamped — the ``SESSION_STALE_AFTER`` bound is the backstop.
    """
    if instance.status not in Task.Status.terminal():
        return
    try:
        instance.session.close_if_idle()
    except Exception:
        logger.exception("Failed to close the session of terminal task %s", instance.pk)


def _enqueue_ticket_transition_task(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Ticket,
    name: str,
    source: str,
    target: str,
    **_kwargs: object,
) -> None:
    """Enqueue the ``@task`` worker of a ticket FSM transition.

    Two keying strategies compose. The NAME map (``_TICKET_TRANSITION_TASKS``)
    covers transition-specific workers (``start``→provision, ``ship``→ship,
    ``retrospect``→retrospect). Teardown is keyed on the TARGET STATE instead
    (derive-don't-enumerate): every transition landing in a terminal state
    purges the ticket's worktrees the instant it is done — ``ignore``→IGNORED,
    ``mark_delivered``→DELIVERED,
    ``mark_review_no_action``/``mark_reviewed_externally``→REVIEW_DELIVERED,
    and the ``mark_merged``/``reconcile_merged``→MERGED merge paths — so a
    frozen/closed ticket's worktrees are reaped rather than piling up. The reaper's
    own analyze-before-wipe keeps any unsynced work regardless.

    Teardown is the side effect of ENTERING a terminal state, so a state-preserving
    transition does not fire it (the sibling of the audit-row suppression in
    ``_log_ticket_transition``): the ticket was already terminal and its worktrees
    were already reaped, so a re-run would mint a duplicate job for work that no
    longer exists. Re-running teardown for a terminal ticket that still holds
    worktrees is ``TeardownDispatch.drain_terminal_backlog``'s job — the artifact
    sweep's cadence-driven drain, not a side effect of an FSM no-op.

    The enqueue itself goes through ``TeardownDispatch.enqueue_once``, the shared seam
    that skips a ticket whose teardown is already queued or running. Entering a
    terminal state is the trigger; whether a job is still needed is the seam's call,
    so this receiver and the operator drain cannot double-queue the same work. The
    executor is bound HERE and handed to the seam, exactly as the name-mapped
    transition workers above are: the ``on_commit`` callback fires after this frame is
    gone, so resolving ``tasks_mod.execute_teardown`` inside it would read a different
    object than the one in scope when the transition ran.

    The deferred import of the executor is call-time (mirroring
    ``_auto_enqueue_task``), so a test patching ``tasks_mod.execute_*``
    still sees its stub. ``transaction.on_commit`` preserves the body's
    "state change + queued work land atomically" guarantee — the worker fires
    only after the transition's save commits.
    """
    from teatree.core import tasks as tasks_mod

    ticket_pk = int(instance.pk)
    executor_name = _TICKET_TRANSITION_TASKS.get(name)
    if executor_name is not None:
        executor = getattr(tasks_mod, executor_name)
        transaction.on_commit(lambda: executor.enqueue(ticket_pk))
    if target in _TERMINAL_TARGET_STATES and source != target:
        teardown = tasks_mod.execute_teardown
        transaction.on_commit(lambda: tasks_mod.TeardownDispatch.enqueue_once(ticket_pk, executor=teardown))


def _enqueue_worktree_transition_task(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Worktree,
    name: str,
    **_kwargs: object,
) -> None:
    """Enqueue the per-worktree ``@task`` worker of a worktree FSM transition.

    ``teardown`` rides this shared path too: it keeps ``db_name`` / ``extra`` on
    the row (the recovery pointers the worker reads), so there is no pre-blank
    snapshot to carry — the worker reads the live row.
    """
    # self-loop-safe: keyed on the transition NAME, not on entering a state, and every
    # ``Worktree`` self-loop is an operator re-invocation of that exact action — re-provision
    # a provisioned tree, restart a running one, re-verify a ready one, and the ``*``-sourced
    # teardown ``clean-all`` fires on a CREATED row. Suppressing it breaks each recovery path.
    executor_name = _WORKTREE_TRANSITION_TASKS.get(name)
    if executor_name is None:
        return
    from teatree.core.worktree import worktree_tasks as worktree_tasks_mod

    executor = getattr(worktree_tasks_mod, executor_name)
    worktree_pk = int(instance.pk)
    transaction.on_commit(lambda: executor.enqueue(worktree_pk))


def _release_issue_markers_on_completion(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Ticket,
    source: str,
    target: str,
    **_kwargs: object,
) -> None:
    """Free the issue-implementer marker(s) when the ticket completes.

    Keyed on the ticket REACHING a terminal-done state (MERGED / DELIVERED /
    REVIEW_DELIVERED / IGNORED): a DISPATCHED/TICKET_CREATED marker holds its budget
    slot until then. The RELINQUISHED states are left untouched — ABANDONED (give-up /
    fleet-claim-steal) and DECLINED (an operator cancelled it) are already terminal and
    each records WHY the attempt ended, which a blanket rewrite to COMPLETED would
    erase. Best-effort: the FSM transition must never block on the marker update.

    Reaching it is an ENTRY, so a state-preserving transition frees nothing: the
    markers went COMPLETED on the first entry, and re-firing rewrites that same
    value once per ticket per replay pass. A marker still held
    against an already-terminal ticket is
    :meth:`ImplementedIssueMarker.objects.reconcile_stale`'s to release — the
    retroactive drain, not a side effect of an FSM no-op.
    """
    if source == target or target not in _TERMINAL_TARGET_STATES or not instance.issue_url:
        return
    try:
        ImplementedIssueMarker.objects.filter(issue_url=instance.issue_url).exclude(
            state__in=ImplementedIssueMarker.State.relinquished()
        ).update(state=ImplementedIssueMarker.State.COMPLETED)
    except Exception:
        logger.exception("Failed to release issue markers for ticket %s (%s)", instance.pk, instance.issue_url)


def register_signals() -> None:
    post_transition.connect(_log_ticket_transition, sender=Ticket, dispatch_uid="ticket_transition_audit")
    post_transition.connect(
        _enqueue_ticket_transition_task,
        sender=Ticket,
        dispatch_uid="ticket_transition_task_enqueue",
    )
    post_transition.connect(
        _enqueue_worktree_transition_task,
        sender=Worktree,
        dispatch_uid="worktree_transition_task_enqueue",
    )
    post_transition.connect(
        _add_slack_reactions_on_transition,
        sender=Ticket,
        dispatch_uid="ticket_transition_slack_reactions",
    )
    post_transition.connect(
        _add_approval_reaction_on_transition,
        sender=PullRequest,
        dispatch_uid="pull_request_approval_reaction",
    )
    post_transition.connect(
        _release_issue_markers_on_completion,
        sender=Ticket,
        dispatch_uid="ticket_completion_release_issue_markers",
    )
    post_save.connect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
    task_signals.task_finished.connect(_admit_after_a_handed_back_run, dispatch_uid="admit_after_handed_back_run")
    checkout_capacity_opened.connect(_admit_after_checkout_capacity, dispatch_uid="checkout_capacity_admission")
    post_save.connect(_close_session_on_terminal_task, sender=Task, dispatch_uid="close_session_on_terminal_task")
    post_save.connect(_schedule_ticket_description, sender=Ticket, dispatch_uid="ticket_stamp_issue_title")
    post_save.connect(_schedule_ticket_description, sender=PullRequest, dispatch_uid="pr_stamp_ticket_description")
    connect_merge_refusal_settlement()
    UnknownOwnCar.connect_settlement()
    connect_task_retirement()
    post_save.connect(_quiet_new_loop_in_every_preset, sender=Loop, dispatch_uid="loop_backfill_presets")
