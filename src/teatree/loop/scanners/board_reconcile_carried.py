"""Rule H of the board janitor: a ticket whose merge requests are all closed settles when a merged one carries its head.

A grouping merge request lands the work of the merge requests it absorbs and closes them, so the member ticket keeps
only closed rows and no other rule reaches it. The forge answers exactly which merged requests to the same branch
contain a closed one's head commit; the earliest becomes the ticket's carrier, is recorded as the one fact "this
ticket's work rides that merge request", and is what the merge evidence gate then confirms. The rule reads the forge
and never writes to it: it settles the ticket to ``merged`` and leaves the issue to the rules that own it.

Every read goes through ``board_reconcile_reads`` — concurrent, and stopped before the scan deadline. A ticket whose
read completed is stamped with ``carried_checked_at``, so the batch rotates through the whole backlog; a read the
deadline stopped is neither judged, stamped nor counted.
"""

import logging
from collections.abc import Callable

from django.db.models import Exists, F, OuterRef
from django.utils import timezone

from teatree.core.evidence.forge_content import PrCarriers
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.carrier_freeze import carry
from teatree.core.models.ticket_ledger import was_reopened_over_url
from teatree.loop.scanners.board_reconcile_apply import collect, scoped, without_voided
from teatree.loop.scanners.board_reconcile_reads import read_concurrently
from teatree.loop.scanners.board_reconcile_report import BoardTransition
from teatree.url_classify import pr_ref

logger = logging.getLogger(__name__)

#: Closed-only tickets rule H reads per run, sized so the standing backlog drains in a day of hourly runs.
CARRIED_INSPECTION_CAP = 20

type AdvanceToMerged = Callable[[Ticket, str], BoardTransition | None]


def _candidates(overlay: str) -> list[Ticket]:
    rows = PullRequest.objects.filter(ticket=OuterRef("pk"))
    pre_merge = (Ticket.pre_ship_states() | Ticket.completable_states()) - {Ticket.State.MERGED}
    return without_voided(
        scoped(
            Ticket.objects.filter(
                Exists(rows.filter(state=PullRequest.State.CLOSED)),
                ~Exists(rows.exclude(state=PullRequest.State.CLOSED)),
                state__in=pre_merge,
                role=Ticket.Role.AUTHOR,
                remote_missing=False,
            ).order_by(F("extra__carried_checked_at").asc(nulls_first=True), "pk"),
            overlay,
        )
    )


def _newest_closed_url(ticket: Ticket) -> str:
    urls = PullRequest.objects.filter(ticket=ticket, state=PullRequest.State.CLOSED).order_by("-pk")
    return urls.values_list("url", flat=True).first() or ""


def _carriers_of(closed_url: str) -> PrCarriers:
    if (ref := pr_ref(closed_url)) is None:
        return PrCarriers(unreadable=f"{closed_url!r} is not a merge request address")
    return CodeHostQuery.for_ref(ref).backend.fetch_pr_carriers(slug=ref.slug, pr_id=ref.pr_id)


def carried_transitions(
    *, overlay: str, dry_run: bool, probe_budget: int, advance: AdvanceToMerged
) -> tuple[list[BoardTransition], int]:
    """Rule H — author tickets with closed merge requests only, settled to ``merged`` through *advance*."""
    batch = _candidates(overlay)[: max(min(probe_budget, CARRIED_INSPECTION_CAP), 0)]
    closed_urls = {ticket.pk: _newest_closed_url(ticket) for ticket in batch}
    reads = dict(read_concurrently(batch, lambda ticket: _carriers_of(closed_urls[ticket.pk])))
    transitions = collect(reads, lambda ticket: _settle(ticket, reads[ticket], dry_run=dry_run, advance=advance))
    return transitions, len(reads)


def _settle(ticket: Ticket, carriers: PrCarriers, *, dry_run: bool, advance: AdvanceToMerged) -> BoardTransition | None:
    if not dry_run:
        ticket.merge_extra(set_keys={"carried_checked_at": timezone.now().isoformat()})
    if carriers.unreadable:
        logger.warning("Board reconcile could not read the carriers of ticket %s: %s", ticket.pk, carriers.unreadable)
    carrier = carriers.first
    return None if carrier is None else settle_carried(ticket, carrier.url, dry_run=dry_run, advance=advance)


def settle_carried(
    ticket: Ticket, carrier_url: str, *, dry_run: bool, advance: AdvanceToMerged
) -> BoardTransition | None:
    """Settle *ticket* on the merged request *carrier_url* its work rides in, unless it was reopened over that one."""
    if was_reopened_over_url(ticket, carrier_url):
        return None
    if not dry_run:
        carry(ticket, carrier_url)
    transition = advance(ticket, f"carried by {carrier_url}")
    if transition is not None and transition.applied:
        ticket.append_context(f"settled: work carried by {carrier_url}")
    return transition
