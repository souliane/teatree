"""Reconcile ticket and review settlement against forge truth.

Rules A through C reconcile linked and directly tracked pull requests. Rules D through H handle
finished, reopened or closed issues and work left out of or carried by a merge.
The cadenced scanner and sync-completions command share this path. The render
pass runs only the network-free portion of rule A.
"""

import logging
from dataclasses import dataclass
from hashlib import sha256
from itertools import chain
from typing import TYPE_CHECKING

from django.db.models import Q
from django_fsm import can_proceed

from teatree.backends.issue_reads import issue_is_done
from teatree.backends.loader import pr_open_state
from teatree.core.backend_protocols import PrOpenState
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.gates.issue_coverage import holds_on_issue
from teatree.core.models.known_issue import KnownIssue, merge_refusal_fingerprint
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.models.ticket_ledger import all_merges_reopened_over
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.board_reconcile_apply import collect, judged, planned, scoped, without_voided
from teatree.loop.scanners.board_reconcile_issue_close import closed_issue_transitions
from teatree.loop.scanners.board_reconcile_issue_reopen import reopened_issue_transitions
from teatree.loop.scanners.board_reconcile_partial_merge import (
    MergeReads,
    settled_probe_reservation,
    settled_remainder_transitions,
    settlement_block,
)
from teatree.loop.scanners.board_reconcile_pr_facts import reconcile_pr_facts
from teatree.loop.scanners.board_reconcile_reads import read_per_overlay, read_pr_states
from teatree.loop.scanners.board_reconcile_report import BoardAction, BoardReconcileReport, BoardTransition
from teatree.loop.scanners.board_reconcile_unmerged import unmerged_transitions
from teatree.url_classify import Forge, forge_of, pr_ref

if TYPE_CHECKING:
    from collections.abc import Collection

    from django.db.models import QuerySet

    from teatree.core.models import Ticket

logger = logging.getLogger(__name__)

#: Forge reads one run may issue. It covers a full board of
#: a few dozen tickets outright while still bounding an unbounded backlog.
DEFAULT_PROBE_BUDGET = 150


@dataclass(slots=True)
class BoardReconcileScanner:
    """Reconcile the ticket FSM against forge truth, reporting each transition."""

    overlay_name: str = ""
    name: str = "board_reconcile"
    facts_only: bool = False

    def scan(self) -> list[ScanSignal]:
        report = reconcile_board(overlay=self.overlay_name, facts_only=self.facts_only)
        for line in report.lines():
            logger.info("board_reconcile: %s", line)
        return [transition.signal() for transition in report.applied]


def reconcile_board(
    *,
    overlay: str = "",
    dry_run: bool = False,
    probe_forge: bool = True,
    probe_budget: int = DEFAULT_PROBE_BUDGET,
    facts_only: bool = False,
) -> BoardReconcileReport:
    """Reconcile every stale ticket against forge truth, returning what changed.

    *overlay* scopes the sweep to one overlay's tickets, so a multi-overlay fan-out
    PARTITIONS the work instead of each slice re-probing the whole board; blank
    sweeps every overlay. *probe_forge* off runs only rule A with no forge read, which
    is what the per-tick render pass wants (an issue-linked ticket waits for a full run);
    the cadenced scanner and the CLI run the full set.
    """
    facts, states = (
        reconcile_pr_facts(overlay=overlay, dry_run=dry_run, probe_budget=probe_budget, read_state=pr_open_state)
        if probe_forge
        else ({}, {})
    )
    fact_probes = facts.get("attempted", 0)
    if facts_only:
        return BoardReconcileReport(transitions=(), probes=fact_probes, dry_run=dry_run, facts=facts)
    remaining = max(0, probe_budget - fact_probes)
    reads = MergeReads(remaining if probe_forge else 0)
    transitions = unmerged_transitions(overlay=overlay, dry_run=dry_run, states=states) if probe_forge else []
    transitions.extend(_merged_pr_row_transitions(overlay=overlay, dry_run=dry_run, reads=reads))
    probes = fact_probes + reads.used
    if probe_forge:
        forge_transitions, forge_probes = _forge_truth_transitions(
            overlay=overlay, dry_run=dry_run, probe_budget=remaining - reads.used, reads=reads
        )
        transitions.extend(forge_transitions)
        probes += forge_probes
    return BoardReconcileReport(transitions=tuple(transitions), probes=probes, dry_run=dry_run, facts=facts)


def _merged_pr_row_transitions(
    *, overlay: str, dry_run: bool, reads: MergeReads, ticket_ids: "Collection[int] | None" = None
) -> list[BoardTransition]:
    """Rule A — every ticket with a MERGED ``PullRequest`` row not yet at its own terminal.

    Both target states are excluded, one per role branch: ``MERGED`` for the author
    branch and ``REVIEW_DELIVERED`` for the reviewer branch. Excluding only the former
    left the reviewer lane non-idempotent — ``mark_review_no_action`` accepts
    ``REVIEW_DELIVERED`` as a source (the self-transition), so a reviewer ticket
    this rule had already correctly closed stayed a candidate forever, re-emitting an
    applied transition with ``from_state == to_state`` on every tick. The rest of each
    transition's source membership — which pointedly refuses the post-merged /
    abandoned states so the FSM is never dragged backward — stays enforced per row by
    the ``can_proceed`` guards, keeping the FSM the single source of truth.

    A reopened ticket keeps its MERGED rows, so without the ``all_merges_reopened_over``
    skip this rule re-merged it within a tick and re-enqueued its worktree teardown.
    """
    from teatree.core.models import PullRequest, Ticket

    candidates = scoped(
        Ticket.objects.filter(pull_requests__state=PullRequest.State.MERGED).exclude(
            state__in=(Ticket.State.MERGED, Ticket.State.REVIEW_DELIVERED)
        ),
        overlay,
    ).distinct()
    if ticket_ids is not None:
        candidates = candidates.filter(pk__in=ticket_ids)
    tickets = [ticket for ticket, reopened in judged(candidates, all_merges_reopened_over) if not reopened]
    reads.read(tickets)
    return collect(
        tickets, lambda ticket: _on_merge_signal(ticket, reason="merged PR row", dry_run=dry_run, reads=reads)
    )


def _tickets_with_urls() -> "QuerySet[Ticket]":
    from teatree.core.models import Ticket

    return Ticket.objects.filter(remote_missing=False).exclude(issue_url="")


def _unsettled_review_history() -> Q:
    from teatree.core.models import Ticket
    from teatree.core.models.ticket_external_review import settled_reviews

    return Q(role=Ticket.Role.REVIEWER, state=Ticket.State.REVIEW_DELIVERED) & ~settled_reviews()


def settle_merged_or_closed(
    *, url: str, state: PrOpenState, ticket_ids: "Collection[int]", carried_ids: "Collection[int]" = ()
) -> list[BoardTransition]:
    """Rules A, B, C and H for one merge request whose live *state* was read: its rows' tickets, its own, its carried.

    *carried_ids* are tickets whose work the merged request carries though they record no row for it: rule H's settle,
    with the issue hold read from that request.
    """
    from teatree.core.models import Ticket
    from teatree.loop.scanners.board_reconcile_carried import settle_carried

    reads = MergeReads(DEFAULT_PROBE_BUDGET)
    transitions = _merged_pr_row_transitions(overlay="", dry_run=False, reads=reads, ticket_ids=ticket_ids)
    own = without_voided(
        _tickets_with_urls().filter(
            ~Q(state__in=_settled_states()) | _unsettled_review_history(), issue_url__iexact=url
        )
    )
    transitions.extend(
        collect(own, lambda ticket: _from_pr_state(ticket, {ticket.issue_url: state}, dry_run=False, reads=reads))
    )
    if state is not PrOpenState.MERGED:
        return transitions

    def advance(ticket: "Ticket", why: str) -> BoardTransition | None:
        return _advance_to_merged(ticket, reason=why, dry_run=False, reads=reads)

    carried = list(Ticket.objects.filter(pk__in=carried_ids).exclude(state__in=_settled_states()))
    if (ref := pr_ref(url)) is not None:
        reads.read(carried, riding=(url, ref))
    transitions.extend(collect(carried, lambda ticket: settle_carried(ticket, url, dry_run=False, advance=advance)))
    return transitions


def _forge_truth_transitions(
    *, overlay: str, dry_run: bool, probe_budget: int, reads: MergeReads
) -> tuple[list[BoardTransition], int]:
    """Run H before F can retire its tickets and leave the unused budget and time for review history."""
    from teatree.loop.scanners.board_reconcile_carried import carried_transitions

    candidates = scoped(_tickets_with_urls(), overlay)
    cursor_key = sha256(overlay.encode()).hexdigest()[:32]
    transitions, used = _direct_pr_transitions(
        candidates.exclude(state__in=_settled_states()),
        scope=f"board_reconcile:direct:{cursor_key}",
        dry_run=dry_run,
        probe_budget=probe_budget,
        reads=reads,
    )
    remaining = probe_budget - used
    carried, used = carried_transitions(
        overlay=overlay,
        dry_run=dry_run,
        probe_budget=remaining // 4,
        advance=lambda ticket, reason: _advance_to_merged(
            ticket, reason=reason, dry_run=dry_run, reads=reads, hold_on_issue=False
        ),
    )
    transitions.extend(carried)
    remaining -= used
    reserved_for_g = settled_probe_reservation(overlay, remaining)
    reserved_for_f = min(max((remaining - reserved_for_g) // 2, 0), _rule_f_candidate_count(overlay))
    reopened, used = reopened_issue_transitions(
        overlay=overlay, dry_run=dry_run, probe_budget=remaining - reserved_for_g - reserved_for_f
    )
    transitions.extend(reopened)
    remaining -= used
    closed, used = closed_issue_transitions(
        overlay=overlay,
        dry_run=dry_run,
        probe_budget=remaining - reserved_for_g,
        already_moved=frozenset(t.ticket_id for t in transitions if t.applied),
    )
    transitions.extend(closed)
    remaining -= used
    held, used = settled_remainder_transitions(
        overlay=overlay,
        dry_run=dry_run,
        probe_budget=remaining,
        already_moved=frozenset(t.ticket_id for t in transitions if t.applied),
    )
    transitions.extend(held)
    remaining -= used
    transitions.extend(_issue_done_transitions(overlay=overlay, dry_run=dry_run))
    history, used = _direct_pr_transitions(
        candidates.filter(_unsettled_review_history()),
        scope=f"board_reconcile:history:{cursor_key}",
        dry_run=dry_run,
        probe_budget=remaining,
        reads=reads,
    )
    transitions.extend(history)
    return transitions, probe_budget - remaining + used


def _direct_pr_transitions(
    candidates: "QuerySet[Ticket]", *, scope: str, dry_run: bool, probe_budget: int, reads: MergeReads
) -> tuple[list[BoardTransition], int]:
    from teatree.core.models import ScanCursor

    if probe_budget <= 0:
        return [], 0
    last_read = ScanCursor.objects.last_read(scope)
    candidates = candidates.order_by("-pk")
    ordered = (
        chain(candidates.filter(pk__lt=int(last_read)), candidates.filter(pk__gte=int(last_read)))
        if last_read is not None and last_read.isdecimal()
        else candidates
    )
    tickets = [ticket for ticket in without_voided(ordered) if forge_of(ticket.issue_url) is not Forge.UNKNOWN][
        :probe_budget
    ]
    states, attempts = read_pr_states(tickets, pr_open_state, record=not dry_run)
    transitions = collect(tickets, lambda ticket: _from_pr_state(ticket, states, dry_run=dry_run, reads=reads))
    if attempts and not dry_run:
        ScanCursor.objects.read(scope, str(attempts[-1].pk))
    return transitions, len(attempts)


def _rule_f_candidate_count(overlay: str) -> int:
    """Rule F's raw pre-ship candidate count — an upper bound for its probe reservation.

    A plain DB ``count()``, never a forge read, so it costs nothing to call before E
    runs. It is an upper bound rather than an exact figure: the real
    ``already_moved`` exclusion (rows E revives this same tick) is not known yet, but
    that can only make the reservation too generous, never starve F below what it
    will actually spend.
    """
    from teatree.core.models import Ticket

    return scoped(
        Ticket.objects.filter(state__in=Ticket.pre_ship_states())
        .exclude(issue_url="")
        .exclude(role=Ticket.Role.REVIEWER)
        .filter(remote_missing=False),
        overlay,
    ).count()


def _settled_states() -> frozenset[str]:
    """States no forge probe can usefully move — the candidate filter for rules B/C only.

    MERGED-or-past plus the abandoned and reviewer terminals and the hold. Rule D does NOT read this
    set (it builds its own candidates from ``completable_states()``), so keeping MERGED
    out of it bought nothing and cost one forge probe per merged ticket per run: rule B
    cannot advance a MERGED ticket and rule C must not drag one to IGNORED.
    """
    from teatree.core.models import Ticket

    return Ticket.inactive_states()


def _from_pr_state(
    ticket: "Ticket",
    states: dict[str, PrOpenState],
    *,
    dry_run: bool,
    reads: MergeReads,
) -> BoardTransition | None:
    """Rules B and C — act only on a DEFINITE forge verdict.

    ``OPEN`` means the work is genuinely in flight and ``UNKNOWN`` means the read
    failed; both leave the ticket exactly where it is, because a ticket must never be
    taken for landed when it is not.
    """
    state = states.get(ticket.issue_url, PrOpenState.UNKNOWN)
    if state is PrOpenState.MERGED:
        return _on_merge_signal(ticket, reason="forge says the PR merged", dry_run=dry_run, reads=reads, pr_state=state)
    if state is PrOpenState.CLOSED:
        reason = "forge says the PR closed unmerged"
        if _is_reviewer(ticket):
            return _close_review(ticket, reason=reason, dry_run=dry_run, pr_state=state)
        return _resolve_ignored(ticket, reason=reason, dry_run=dry_run)
    return None


def _is_reviewer(ticket: "Ticket") -> bool:
    from teatree.core.models import Ticket

    return ticket.role == Ticket.Role.REVIEWER


def _on_merge_signal(
    ticket: "Ticket", *, reason: str, dry_run: bool, reads: MergeReads, pr_state: PrOpenState | None = None
) -> BoardTransition | None:
    if _is_reviewer(ticket):
        return _close_review(ticket, reason=reason, dry_run=dry_run, pr_state=pr_state)
    return _advance_to_merged(ticket, reason=reason, dry_run=dry_run, reads=reads)


def _close_review(
    ticket: "Ticket", *, reason: str, dry_run: bool, pr_state: PrOpenState | None
) -> BoardTransition | None:
    from teatree.core.models import Ticket
    from teatree.core.models.ticket_external_review import record_settled_reviews

    if not can_proceed(ticket.mark_review_no_action):
        return None
    from_state = ticket.state
    if dry_run:
        return planned(ticket, Ticket.State.REVIEW_DELIVERED, BoardAction.REVIEW_CLOSED, reason)
    if from_state != Ticket.State.REVIEW_DELIVERED:
        ticket.mark_review_no_action()
        ticket.save()
    if pr_state is not None:
        record_settled_reviews(ticket.issue_url, pr_state, ticket_id=ticket.pk)
    logger.info("Board reconcile closed review ticket %s (%s)", ticket.pk, reason)
    return BoardTransition(
        ticket_id=int(ticket.pk),
        issue_url=ticket.issue_url,
        from_state=from_state,
        to_state=ticket.state,
        action=BoardAction.REVIEW_CLOSED,
        reason=reason,
        applied=True,
    )


def _issue_done_transitions(*, overlay: str, dry_run: bool) -> list[BoardTransition]:
    """Rule D — post-ship AUTHOR tickets whose upstream issue the overlay calls done.

    Reviewer tickets are excluded rather than routed to ``_close_review``, because
    ``advance_to_delivered`` IS the author ladder: its walk transits MERGED, so a
    reviewer ticket admitted here becomes the same irreversible ghost rules A/B/C
    guard against. No reviewer terminal is reachable from the completable states
    either — ``mark_review_no_action`` does not accept PR_OPENED/REVIEW_REQUESTED/MERGED — so
    skipping is the whole correct action, not a deferral.
    """
    from teatree.core.models import Ticket

    candidates = without_voided(
        scoped(
            Ticket.objects.filter(state__in=Ticket.completable_states())
            .exclude(issue_url="")
            .exclude(role=Ticket.Role.REVIEWER)
            .filter(remote_missing=False),
            overlay,
        )
    )
    done = _issue_done_urls(candidates)
    return collect(
        [t for t in candidates if t.issue_url in done],
        lambda ticket: _advance_to_delivered(ticket, dry_run=dry_run),
    )


def _issue_done_urls(tickets: "list[Ticket]") -> set[str]:
    """The subset of *tickets*' issue URLs the owning overlay reports as done."""
    return {ticket.issue_url for ticket, done in read_per_overlay(tickets, issue_is_done) if done}


def _advance_to_merged(
    ticket: "Ticket", *, reason: str, dry_run: bool, reads: MergeReads, hold_on_issue: bool = True
) -> BoardTransition | None:
    """Drive one ticket to MERGED, or report the intent under *dry_run*; one with a PR still open stays put.

    *hold_on_issue* off skips the acceptance-item hold, which reads a merged pull request of the ticket's own.
    """
    from teatree.core.models import Ticket

    if (
        ticket.state == Ticket.State.MERGED
        or not can_proceed(ticket.reconcile_merged)
        or has_open_merge_request(ticket)
    ):
        return None
    if hold_on_issue and holds_on_issue(ticket):
        if (read := reads.reading_of(ticket)) is None:
            return None
        if (blocked := settlement_block(ticket, read, reason=reason, dry_run=dry_run)) is not None:
            return blocked
    from_state = ticket.state
    if dry_run:
        return planned(ticket, Ticket.State.MERGED, BoardAction.ADVANCED_MERGED, reason)
    from teatree.core.gates.merge_evidence_gate import record_confirmed_forge_merge

    if not record_confirmed_forge_merge(ticket):
        error = "forge reported MERGED without a verifiable merged commit SHA"
        issue = KnownIssue.objects.record_signal(
            HealthSignal(
                fingerprint=merge_refusal_fingerprint(ticket.pk),
                severity=KnownIssue.Severity.WARNING,
                kind="board_merge_refused",
                overlay=ticket.overlay,
                summary=f"Ticket #{ticket.pk}: {error}",
                evidence_url=ticket.issue_url,
            )
        )
        if issue.auto_resolve:
            issue.auto_resolve = False
            issue.save(update_fields=["auto_resolve"])
        return BoardTransition(
            ticket_id=int(ticket.pk),
            issue_url=ticket.issue_url,
            from_state=from_state,
            to_state=from_state,
            action=BoardAction.REFUSED,
            reason=reason,
            applied=False,
            error=error,
        )
    ticket.reconcile_merged()
    ticket.save()
    logger.info("Board reconcile advanced ticket %s %s → merged (%s)", ticket.pk, from_state, reason)
    return BoardTransition(
        ticket_id=int(ticket.pk),
        issue_url=ticket.issue_url,
        from_state=from_state,
        to_state=ticket.state,
        action=BoardAction.ADVANCED_MERGED,
        reason=reason,
        applied=True,
    )


def _resolve_ignored(ticket: "Ticket", *, reason: str, dry_run: bool) -> BoardTransition | None:
    """Resolve one abandoned ticket to IGNORED, or report the intent under *dry_run*."""
    from teatree.core.models import Ticket

    if not can_proceed(ticket.ignore):
        return None
    from_state = ticket.state
    if dry_run:
        return planned(ticket, Ticket.State.IGNORED, BoardAction.IGNORED_CLOSED, reason)
    ticket.ignore()
    ticket.save()
    logger.info("Board reconcile resolved ticket %s %s → ignored (%s)", ticket.pk, from_state, reason)
    return BoardTransition(
        ticket_id=int(ticket.pk),
        issue_url=ticket.issue_url,
        from_state=from_state,
        to_state=ticket.state,
        action=BoardAction.IGNORED_CLOSED,
        reason=reason,
        applied=True,
    )


def _advance_to_delivered(ticket: "Ticket", *, dry_run: bool) -> BoardTransition | None:
    """Walk one post-ship ticket toward DELIVERED, or report the intent under *dry_run*.

    Delegates to ``Ticket.advance_to_delivered`` so this path keeps the atomic-per-step,
    refusal-safe semantics: a mid-chain gate refusal leaves the earlier steps persisted
    and is reported as the landing state rather than escaping as an exception.
    """
    from teatree.core.models import Ticket

    reason = "upstream issue done"
    if dry_run:
        return planned(ticket, Ticket.State.DELIVERED, BoardAction.ADVANCED_DELIVERED, reason)
    if ticket.state in {Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED}:
        from teatree.core.gates.merge_evidence_gate import record_confirmed_forge_merge

        record_confirmed_forge_merge(ticket)
        if has_open_merge_request(ticket):
            return None
    outcome = ticket.advance_to_delivered()
    if outcome.refused:
        logger.warning("Board reconcile refused on ticket %s (%s): %s", ticket.pk, ticket.issue_url, outcome.error)
    elif not outcome.advanced:
        return None
    else:
        logger.info(
            "Board reconcile advanced ticket %s %s → %s (%s)", ticket.pk, outcome.from_state, outcome.to_state, reason
        )
    return BoardTransition(
        ticket_id=int(ticket.pk),
        issue_url=ticket.issue_url,
        from_state=outcome.from_state,
        to_state=outcome.to_state,
        action=BoardAction.REFUSED if outcome.refused else BoardAction.ADVANCED_DELIVERED,
        reason=reason,
        applied=outcome.advanced,
        error=outcome.error or "",
    )
