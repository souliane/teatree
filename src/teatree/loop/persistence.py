"""Persist agent-kind dispatch actions as Ticket + Task DB rows.

The statusline is for *displaying*; the DB is for *orchestrating*. When
the tick produces a ``DispatchAction(kind="agent", …)`` — a reviewer
request, an auto-start orchestrator, etc. — this module translates the
action into the appropriate ``Ticket`` and initial ``Task`` rows. The
``/loop`` slot then reads pending Tasks via the loop CLI and spawns
sub-agents in-session.

Idempotency lives here, not at the scanner layer: scanners may emit on
every tick (the ``ReviewerPrsScanner`` cache only updates when the
review task actually completes), but a duplicate enqueue is a no-op
because we look up the existing Ticket+Task before creating new rows.
"""

import logging
from typing import TYPE_CHECKING, TypedDict, Unpack

from django.db import transaction

from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.core import overlay_loader
from teatree.core.factory.phase_task_mint import create_phase_task, has_open_task, has_open_work
from teatree.core.intake.board_revision import BoardPublication, snapshot_ticket_fields
from teatree.core.intake.named_row import row_is_named
from teatree.core.intake.nit_priority import nit_ticket_extra
from teatree.core.intake.queue_order import BOARD_REVISION_KEY, issue_order_fields
from teatree.core.intake.standing_start import start_on_standing_yes
from teatree.core.intake.ticket_kind_classification import TicketOrigin, classify_ticket_kind
from teatree.core.merge.head_overlap import overlaps_remembered
from teatree.core.models import ImplementedIssueMarker, PullRequest, RedMrFixAttempt, Task, Ticket
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.ticket_review_admission import class_as_our_merge_request
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.loop.dispatch import DispatchAction
from teatree.loop.dispatch_gates import fix_kind_of
from teatree.loop.dispatch_tables import PERSISTED_AT_SOURCE_ZONES, ActionPayload
from teatree.loop.fix_dispatch import fix_head_refusal, merge_target_by_code
from teatree.loop.own_mr_fix_rounds import fix_brief, fix_claim_held, start_fix_round
from teatree.loop.persistence_fix_round import debuggable, fix_round_ticket
from teatree.loop.persistence_intake_marker import abandon_provisional, link_claimed_marker
from teatree.loop.persistence_overlay import owning_overlay, reconcile_existing_overlay
from teatree.utils.forge import forge_from_remote
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra

logger = logging.getLogger(__name__)


class AutoCreationRefusedError(TaskMintRefusedError):
    """A loop would open a ticket the instance does not let it open; nothing was written."""


def persist_agent_actions(
    actions: list[DispatchAction],
    *,
    errors: dict[str, str] | None = None,
) -> list[Task]:
    """Translate ``kind="agent"`` actions into DB rows; return the newly created Tasks.

    The DB is the dispatch queue: every agent zone a ``dispatch_*`` path emits
    is a COMPLETE executor contract here — routed by ``zone`` to a per-zone
    handler (``_ZONE_HANDLERS``) that creates the ``Ticket`` + initial ``Task``
    the ``/loop`` slot then dispatches. A ``pending_task`` re-emission (carrying
    the existing row's ``task_id``) is persisted-by-construction, so it is a
    deliberate no-op.

    Fail-loud: an agent zone with no handler that is NOT a persisted-at-source zone is a
    *dropped dispatch* — it records ``errors["persist:<zone>"]`` (rendered in
    ``action_needed``) instead of a silent ``logger.debug``, so a new producer with no
    consumer is visible. ``errors`` is the ``TickReport.errors`` sink threaded from
    ``tick_recovery._persist_agent_dispatches``.
    """
    created: list[Task] = []
    with overlaps_remembered():
        for action in actions:
            if action.kind != "agent":
                continue
            task = _persist_one(action, errors)
            if task is not None:
                created.append(task)
    return created


def _persist_one(action: DispatchAction, errors: dict[str, str] | None) -> Task | None:
    # A ``pending_task`` re-emission carries the existing row's ``task_id``: the
    # Task is already in the DB (persisted at source), so persisting is a
    # deliberate no-op. Checked before the handler lookup because a persisted
    # zone (e.g. ``t3:coder``) overlaps a handler zone (skill-drift → t3:coder):
    # only the NEW-work action (no ``task_id``) must reach the handler.
    if "task_id" in action.payload:
        return None
    handler = _ZONE_HANDLERS.get(action.zone)
    if handler is None:
        if action.zone not in PERSISTED_AT_SOURCE_ZONES:
            _record_persist_error(errors, action.zone, f"unhandled agent dispatch zone {action.zone!r}")
            logger.error("No persistence handler for agent zone %r (detail=%r)", action.zone, action.detail)
        return None
    try:
        return handler(action)
    except AutoCreationRefusedError:
        return None
    except TaskMintRefusedError as refused:
        logger.info("Persistence for zone %r minted nothing: %s", action.zone, refused)
        return None
    except Exception as exc:
        logger.exception("Persistence handler for zone %r failed", action.zone)
        _record_persist_error(errors, action.zone, f"{type(exc).__name__}: {exc}")
        return None


def _record_persist_error(errors: dict[str, str] | None, zone: str, detail: str) -> None:
    if errors is not None:
        errors[f"persist:{zone}"] = detail


def _handle_reviewer(action: DispatchAction) -> Task | None:
    """Reviewer-requested PR → Ticket(role=reviewer) + Task(phase=reviewing)."""
    from teatree.loop.persistence_reviewer import handle_reviewer

    return handle_reviewer(action)


def _handle_orchestrator(action: DispatchAction) -> Task | None:
    """Auto-start assigned issue → Ticket(role=author) + Task(phase=planning).

    Only fires for ``issue_intake.admitted`` signals that carry ``auto_start=True`` (the
    dispatcher already filtered). The scheduled planning task is then dispatched per-phase
    by the loop — ``pending_task`` signals route directly to the phase's own agent, not
    through ``t3:orchestrator``.

    PLANNING, not coding: the plan-before-dispatch gate refuses
    ``t3:coder`` on a ticket with no ``PlanArtifact``, so intake's coding task failed
    ``plan_missing`` hourly and nothing scheduled the planning that would satisfy it.
    ``Ticket.plan()`` schedules the coding one rung later, where the gate is satisfied.
    """
    payload = action.payload
    if payload.get("auto_start") is not True:
        return None
    issue_url = str(payload.get("issue_url") or payload.get("url") or "")
    if not issue_url:
        logger.debug("Skipping t3:orchestrator action with no issue_url: %r", action.detail)
        return None
    raw_issue = payload.get("raw")
    if (ticket := _accept_intake(payload, issue_url, raw_issue)) is None:
        return None
    # A loop/coordinator-built ticket must have a durable phase-
    # attestation session even when scheduling below is skipped (role
    # mismatch / not NOT_STARTED / open task), so the shipping gate can
    # reconcile real work instead of fail-closing on "no session".
    ticket.ensure_session()
    if (
        ticket.role != Ticket.Role.AUTHOR
        or has_open_task(ticket, phase="coding")
        or ticket.state != Ticket.State.NOT_STARTED
    ):
        return None
    if isinstance(approved_by := payload.get("start_approved_by"), str) and approved_by:
        source = StartSource(payload.get("start_approval_source", StartSource.CARD))
        approve_start(ticket, by=approved_by, source=source)
    issue = raw_issue if isinstance(raw_issue, dict) else payload.get("issue")
    start_on_standing_yes(ticket, issue if isinstance(issue, dict) else None)
    return ticket.begin_planning()


def _accept_intake(payload: ActionPayload, issue_url: str, raw_issue: object) -> Ticket | None:
    scan_tag = str(payload.get("overlay") or "")
    overlay = owning_overlay(issue_url, scan_tag)
    revision = raw_issue.get(BOARD_REVISION_KEY) if isinstance(raw_issue, dict) else None
    with transaction.atomic():
        publication = BoardPublication.lock(scan_tag) if revision is not None else None
        marker = None
        if publication is not None:
            marker = (
                ImplementedIssueMarker.objects.select_for_update()
                .filter(
                    overlay=scan_tag,
                    issue_url=issue_url,
                    state=ImplementedIssueMarker.State.DISPATCHED,
                    ticket__isnull=True,
                )
                .first()
            )
            if marker is None or marker.dispatch_token != payload.get("claim_token"):
                return None
            if not publication.is_current(revision) or overlay != scan_tag:
                abandon_provisional(marker)
                return None

        if (ticket := _intake_ticket(payload, issue_url, overlay)) is None:
            return None
        if marker is not None and ticket.overlay != scan_tag:
            abandon_provisional(marker)
            return None
        if fields := _intake_fields(raw_issue):
            if publication is not None:
                fields = snapshot_ticket_fields(ticket, fields, publication.fence.generation)
            if fields:
                ticket.merge_extra(set_keys=fields)
        link_claimed_marker(ticket, issue_url, provisional=marker)
        return ticket


def _intake_ticket(payload: ActionPayload, issue_url: str, overlay: str) -> Ticket | None:
    # An admin's message and a filed smoke run each name the row; only a row nobody named waits on the setting.
    ordered = payload.get("start_approval_source") in {StartSource.ADMIN_MESSAGE, StartSource.SMOKE_RUN}
    if not (ordered or can_auto_create(AutoSource.INTAKE) or row_is_named(issue_url)):
        return None
    requested_by = payload.get("requested_by")
    ticket, created = Ticket.objects.get_or_create(
        issue_url=issue_url,
        defaults={
            "overlay": overlay,
            "role": Ticket.Role.AUTHOR,
            **({"extra": {"requested_by": requested_by}} if isinstance(requested_by, str) and requested_by else {}),
        },
    )
    author = payload.get("author")
    forge = forge_from_remote(issue_url)
    if forge and isinstance(author, str) and author.strip():
        ticket.record_requester(f"{forge}:{author.strip()}")
    reconcile_existing_overlay(ticket, created=created)
    return ticket


def _intake_fields(raw_issue: object) -> "TicketExtra":
    if not isinstance(raw_issue, dict):
        return {}
    return nit_ticket_extra(issue_order_fields(raw_issue), raw_issue)


class _NewRow(TypedDict, total=False):
    extra: "TicketExtra"
    kind: Ticket.Kind


def get_or_create_ticket(
    url: str, *, role: str, overlay: str, source: AutoSource, **fields: Unpack[_NewRow]
) -> tuple[Ticket, bool]:
    """``get_or_create`` a ticket keyed on ``url`` + reconcile its overlay.

    The shared ticket-row primitive for the correction-zone handlers below
    (red-card / e2e / skill-drift / answerer). ``overlay`` is the
    already-resolved owning overlay (a real forge URL resolves via
    :func:`~teatree.loop.persistence_overlay.owning_overlay`; a synthetic ``<scheme>://…`` key uses the scan tag).
    ``reconcile_existing_overlay`` re-infers a pre-existing row from its
    ``issue_url`` and never blanks a set value, so a synthetic key whose
    inference is empty is left untouched.

    ``source`` says who would open the row: a refusal raises :class:`AutoCreationRefusedError` before any write, and
    a row already named (:func:`row_is_named`) is served whatever the instance allows.

    ``kind`` is stamped only on a freshly-created row (``defaults``); the
    correction-origin handlers pass ``FIX`` so the fix-record DoD gate and S2
    defect-escape signal actually see the corrective work they are meant to.

    An author dispatch keyed on a PR the ledger already attributes lands on that owning
    ticket, never on a second, URL-keyed one: the fix round it carries needs no plan.
    """
    if role == Ticket.Role.AUTHOR and (pr := pr_ref_from_url(url)) is not None:
        owner = PullRequest.objects.owning_ticket(slug=pr.slug, pr_id=pr.pr_id, pr_url=url)
        if owner is not None:
            return owner, False
    if not can_auto_create(source) and not row_is_named(url):
        raise AutoCreationRefusedError(url)
    ticket, created = Ticket.objects.get_or_create(
        issue_url=url,
        defaults={
            "overlay": overlay,
            "role": role,
            "extra": fields.get("extra") or {},
            "kind": fields.get("kind", Ticket.Kind.FEATURE),
        },
    )
    reconcile_existing_overlay(ticket, created=created)
    return ticket, created


def _handle_orchestrator_zone(action: DispatchAction) -> Task | None:
    """Route the shared ``t3:orchestrator`` zone by payload shape.

    Two distinct signals dispatch to this one zone: the auto-start kickoff
    (``issue_intake.admitted``, carrying ``auto_start``) and the RED CARD corrective
    signal (carrying ``row_id`` with NO ``auto_start``). ``_handle_orchestrator``
    ignores a payload whose ``auto_start`` is not ``True``, so the RED CARD path has its
    OWN handler here.
    """
    payload = action.payload
    if payload.get("row_id") and payload.get("auto_start") is not True:
        return _handle_red_card(action)
    return _handle_orchestrator(action)


def _handle_red_card(action: DispatchAction) -> Task | None:
    """RED CARD signal → author ticket + corrective ``coding`` task, planned first.

    Stamps the ``RedCardSignal`` row id into ``ticket.extra`` so the corrective
    agent can identify the upstream teatree gap, file the enforcement issue, and
    record it back via ``RedCardSignal.link_issue``. Keyed on a synthetic
    ``redcard://signal/<row_id>`` url so re-observing the same signal is
    idempotent (one corrective ticket per red card).
    """
    payload = action.payload
    row_id = payload.get("row_id")
    if not row_id:
        logger.debug("Skipping red_card action with no row_id: %r", action.detail)
        return None
    ticket, _created = get_or_create_ticket(
        f"redcard://signal/{row_id}",
        role=Ticket.Role.AUTHOR,
        overlay=str(payload.get("overlay") or ""),
        source=AutoSource.CORRECTION,
        extra={
            "red_card_signal_id": row_id,
            "red_card_signal_kind": str(payload.get("signal_kind") or ""),
            "red_card_signal_text": str(payload.get("signal_text") or ""),
            "red_card_offending_text": str(payload.get("offending_message_text") or ""),
        },
        kind=classify_ticket_kind(origin=TicketOrigin.CORRECTION),
    )
    if ticket.role != Ticket.Role.AUTHOR or has_open_work(ticket, phase="coding"):
        return None
    return ticket.schedule_implementing(
        "coding",
        reason=(
            "Auto-scheduled RED CARD corrective action — identify the upstream teatree gap, "
            "file the enforcement issue, and record it via RedCardSignal.link_issue"
        ),
    )


def _handle_debug(action: DispatchAction) -> Task | None:
    """Un-mergeable own PR (``my_pr.failed`` / ``my_pr.conflicted``) → author ticket + ``debugging`` task.

    A confirmed live head permits dispatch. The dispatch and stall repair share the round's attempt claim,
    which rolls back with a failed task write. The kind determines the remedy and the posture governs replies.
    """
    payload = action.payload
    note_hooks = [overlay.red_mr_fix_note for overlay in overlay_loader.get_all_overlays().values()]
    fix_note = next((hook for hook in note_hooks if hook is not None), lambda _kind, _url: "")
    pr_url = str(payload.get("pr_url") or payload.get("url") or "")
    if not pr_url:
        logger.debug("Skipping t3:debug action with no pr_url: %r", action.detail)
        return None
    with transaction.atomic():
        ticket = fix_round_ticket(pr_url, payload)
        if ticket is None:
            return None
        class_as_our_merge_request(ticket)
        if not debuggable(ticket, payload):
            return None
    # The forge reads and head comparisons run outside a transaction: inside one they held its locks for minutes.
    if refusal := fix_head_refusal(payload, pr_url):
        logger.info("Fix for %s waits: %s", pr_url, refusal)
        return None
    if (
        fix_kind_of(payload) == RedMrFixAttempt.Kind.MERGE_CONFLICT
        and not fix_claim_held(payload)
        and merge_target_by_code(ticket, payload, pr_url)
    ):
        return None
    return start_fix_round(
        ticket,
        payload,
        brief=lambda: fix_brief(payload, pr_url) + fix_note(fix_kind_of(payload), pr_url),
        ready=lambda current: debuggable(current, payload),
    ).task


def _handle_skill_drift(action: DispatchAction) -> Task | None:
    """Skill-drift finding (``skill_drift_detected``) → author ticket + ``coding`` task.

    Emission is deduped by the scanner's own ``AssessFinding`` ledger. Keyed on a
    synthetic ``skill-drift://<repo>/<file>`` url so one drift finding maps to one
    corrective coding ticket.
    """
    payload = action.payload
    repo = str(payload.get("repo") or "")
    file_path = str(payload.get("file_path") or payload.get("path") or "")
    if not repo or not file_path:
        logger.debug("Skipping skill-drift action with incomplete payload: %r", action.detail)
        return None
    ticket, _created = get_or_create_ticket(
        f"skill-drift://{repo}/{file_path}",
        role=Ticket.Role.AUTHOR,
        overlay=str(payload.get("overlay") or ""),
        source=AutoSource.CORRECTION,
        extra={
            "drift_repo": repo,
            "drift_file": file_path,
            "drift_fingerprint": str(payload.get("finding_fingerprint") or ""),
        },
        kind=classify_ticket_kind(origin=TicketOrigin.CORRECTION),
    )
    if ticket.role != Ticket.Role.AUTHOR or has_open_work(ticket, phase="coding"):
        return None
    return ticket.schedule_implementing(
        "coding",
        reason=f"Auto-scheduled skill-drift fix — {file_path}",
    )


def _handle_answerer(action: DispatchAction) -> Task | None:
    """Inbound question (``incoming_event.task_needed`` answering) → author ticket + ``answering`` task.

    Keyed on a synthetic ``answer://event/<event_id>`` url (the inbound event has
    no forge URL) so re-observing the same event is idempotent.
    """
    payload = action.payload
    event_id = payload.get("event_id")
    if not event_id:
        logger.debug("Skipping answerer action with no event_id: %r", action.detail)
        return None
    ticket, _created = get_or_create_ticket(
        f"answer://event/{event_id}",
        role=Ticket.Role.AUTHOR,
        overlay=str(payload.get("overlay") or ""),
        source=AutoSource.CORRECTION,
        extra={"answer_event_id": event_id, "answer_detail": str(payload.get("detail") or "")},
    )
    if ticket.role != Ticket.Role.AUTHOR or has_open_task(ticket, phase="answering"):
        return None
    return create_phase_task(
        ticket,
        phase="answering",
        agent_id="answerer",
        reason="Auto-scheduled answer — respond to the inbound question",
    )


#: The COMPLETE executor contract: every non-``pending_task`` agent zone a
#: ``dispatch_*`` path emits maps to a handler that creates its Ticket + Task.
#: ``tests/conformance/test_registry_parity.py`` asserts
#: ``AGENT_ZONES == set(_ZONE_HANDLERS) | PERSISTED_AT_SOURCE_ZONES`` so a new
#: producer with no consumer fails CI instead of silently dropping the dispatch.
_ZONE_HANDLERS = {
    "t3:reviewer": _handle_reviewer,
    "t3:orchestrator": _handle_orchestrator_zone,
    "t3:debug": _handle_debug,
    "t3:coder": _handle_skill_drift,
    "t3:answerer": _handle_answerer,
}

#: The ``(role, phase)`` pairs the handlers above write rows on — asserted a
#: subset of ``SUBAGENT_BY_PHASE`` by the parity test so every persisted row has
#: a claimer that can dispatch it (a row no phase agent can pick up fails CI).
_HANDLER_TARGET_PHASES: frozenset[tuple[str, str]] = frozenset(
    {
        ("reviewer", "reviewing"),  # _handle_reviewer
        ("author", "planning"),  # _handle_orchestrator, and every unplanned corrective ticket below
        ("author", "coding"),  # _handle_red_card / _handle_skill_drift
        ("author", "debugging"),  # _handle_debug
        ("author", "answering"),  # _handle_answerer
    },
)


__all__ = ["persist_agent_actions"]
