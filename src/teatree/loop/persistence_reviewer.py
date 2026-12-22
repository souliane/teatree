"""Persistence handler for the reviewer-requested-PR dispatch zone.

Split out of :mod:`teatree.loop.persistence` to keep that hub under the module-health LOC
cap, and cohesive on its own terms: everything here decides whether a reviewing task is
owed for a pull request, and mints it when it is.

Three rungs say not to mint — one is already open, this head was already reviewed, or no
verdict this review produced could be recorded at all. The last keeps a pull request
carrying no recorded head from paying for a review whose verdict could not be kept.

Imports the hub's shared ticket helpers at top level; the hub imports this module only
lazily, the same load-bearing edge :mod:`teatree.loop.persistence_self_pr_review` relies
on to break the cycle.
"""

import logging

from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.core.factory.phase_task_mint import open_task_in_phase
from teatree.core.intake.named_row import row_is_named
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import head_sha_unreadable
from teatree.core.modelkit.review_state import review_discharged_at
from teatree.core.models import Task, Ticket
from teatree.core.models.ticket_external_review import ReviewDeclined, schedule_external_review
from teatree.core.models.ticket_review_admission import STOPPED_REASON, hold_at
from teatree.core.review.forge_actors import is_renovate_mr
from teatree.loop.dispatch import DispatchAction
from teatree.loop.dispatch_tables import ActionPayload
from teatree.loop.persistence_overlay import owning_overlay, reconcile_existing_overlay
from teatree.loop.review_claim_signals import cover_dispatched_mention
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


def handle_reviewer(action: DispatchAction) -> Task | None:
    """Reviewer-requested PR → Ticket(role=reviewer) + Task(phase=reviewing).

    The ``self_pr`` payload flag (set by the Claude self-PR scanner) routes
    to :func:`_handle_self_pr_review` — the SAME ``t3:reviewer`` agent + reviewing
    phase, but per-SHA deduped via :class:`SelfPrReviewClaim` because the self-PR
    scanner emits unconditionally every tick (the colleague path is deduped by the
    reviewer cache instead).
    """
    payload = action.payload
    if payload.get("self_pr"):
        # Lazy: the sibling imports this module's shared ticket/task helpers, so it
        # can only be imported after this module finishes loading (breaks the cycle).
        from teatree.loop.persistence_self_pr_review import handle_self_pr_review

        return handle_self_pr_review(action)
    pr_url = str(payload.get("url") or "")
    if not pr_url:
        logger.debug("Skipping t3:reviewer action with no url: %r", action.detail)
        return None
    if isinstance(raw := payload.get("raw"), dict) and is_renovate_mr(raw):
        logger.debug("No reviewer ticket for %s: the own merge request lane reviews a Renovate merge request", pr_url)
        return None
    if not can_auto_create(AutoSource.REVIEWER) and not row_is_named(pr_url):
        cover_dispatched_mention(payload)
        return None
    head_sha = str(payload.get("head_sha") or "").strip()
    scan_tag = str(payload.get("overlay") or "")
    ticket, created = Ticket.objects.get_or_create(
        issue_url=pr_url,
        defaults={
            "overlay": owning_overlay(pr_url, scan_tag),
            "role": Ticket.Role.REVIEWER,
        },
    )
    reconcile_existing_overlay(ticket, created=created)
    return _mint_for_reviewer_row(ticket, payload=payload, pr_url=pr_url, head_sha=head_sha)


def _mint_for_reviewer_row(ticket: Ticket, *, payload: ActionPayload, pr_url: str, head_sha: str) -> Task | None:
    if ticket.role != Ticket.Role.REVIEWER:
        logger.debug(
            "Ticket %s exists with role=%s, not promoting to reviewer for PR %s",
            ticket.pk,
            ticket.role,
            pr_url,
        )
        cover_dispatched_mention(payload)
        return None
    head_sha = head_sha or _read_live_head(ticket, pr_url)
    if not head_sha:
        return None
    if payload.get("invalidates_discharge"):
        ticket.merge_extra(pop_keys=["discharged_sha"])
    return _mint_reviewer_task(ticket, payload=payload, head_sha=head_sha)


def _read_live_head(ticket: Ticket, pr_url: str) -> str:
    ref = pr_ref_from_url(pr_url)
    if ref is None:
        logger.warning("Not minting a review for ticket %s: unrecognised pull request URL", ticket.pk)
        return ""
    try:
        head = CodeHostQuery.for_ref(ref).live_head_read()
    except Exception:
        logger.exception("Not minting a review for ticket %s: forge head read failed", ticket.pk)
        return ""
    if head_sha_unreadable(head.sha, require_commit=True):
        logger.warning("Not minting a review for ticket %s: forge head unreadable", ticket.pk)
        return ""
    return head.sha


def _mint_reviewer_task(ticket: Ticket, *, payload: ActionPayload, head_sha: str) -> Task | None:
    """Schedule *ticket*'s reviewing task, or ``None`` when a rung says not to.

    Two rungs, each a reason NOT to mint: one is already open, or one already reviewed this head. The head is
    recorded only beside a task (the open one re-aimed, or the one minted), never on a decline.
    """
    open_task = open_task_in_phase(ticket, phase="reviewing")
    if open_task is not None:
        ticket.rearm_review_at(head_sha)
        cover_dispatched_mention(payload)
        _link_broadcast_reviewer_task(payload, open_task)
        return None
    if review_discharged_at(ticket.extra, head_sha):
        # The MR was already independently reviewed AND
        # approved (e.g. an out-of-band review pass) at the CURRENT head
        # SHA. There is no *open* reviewing Task — the prior dedup
        # (open-task-only) re-enqueued review every tick. A recorded
        # forge approval matching the current head is authoritative
        # "already reviewed"; a SHA move resets it via the mismatch path
        # above, so a genuinely new revision is still reviewed.
        logger.debug("PR %s already approved at head %s — not re-enqueuing review", ticket.issue_url, head_sha)
        cover_dispatched_mention(payload)
        return None
    result = schedule_external_review(ticket, head_sha=head_sha)
    if isinstance(result, ReviewDeclined):
        if result is ReviewDeclined.RETIRED or not ticket.admits_review() or _stopped_at(ticket, head_sha):
            cover_dispatched_mention(payload)
        return None
    cover_dispatched_mention(payload)
    _link_broadcast_reviewer_task(payload, result)
    return result


def _stopped_at(ticket: Ticket, head_sha: str) -> bool:
    ticket.refresh_from_db(fields=["extra"])
    return hold_at(ticket, head_sha) == STOPPED_REASON


def _link_broadcast_reviewer_task(payload: ActionPayload, task: Task) -> None:
    """Record the covering reviewer task on the ``ScannedBroadcast`` row that emitted it.

    Closes the broadcast ledger's emission gate: until the row knows which task
    covers it, ``ScannedBroadcast.awaiting_reviewer_dispatch`` keeps re-emitting
    the review intent every tick. Best-effort — a broadcast that has since been
    deleted must never break the dispatch it is auditing.
    """
    broadcast_id = payload.get("broadcast_id")
    if not broadcast_id:
        return
    from teatree.core.models import ScannedBroadcast

    row = ScannedBroadcast.objects.filter(pk=broadcast_id).first()
    if row is not None:
        row.attach_reviewer_task(str(task.pk))
