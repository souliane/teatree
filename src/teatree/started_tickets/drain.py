"""Queue the push of the commits a slot left behind, then act on the outcome the worker recorded for it."""

from collections.abc import Callable
from dataclasses import dataclass

from django.db import transaction

from teatree.core.backend_protocols import PrOpenState
from teatree.core.merge.forge_merge_record import ForgeMerge
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.models import MergeVoid, PullRequest, Ticket
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.models.ticket_status import pr_open_hold
from teatree.forge_client import forge_merged_lookup
from teatree.loop.scanners.board_reconcile import settle_merged_or_closed
from teatree.started_tickets import merge_request_heads, parks, push_job, recovery, stranded
from teatree.started_tickets.verdict import Kind, Verdict, unreadable_reason


def describe(verdict: Verdict) -> str:
    if verdict.merged:
        return f"would record the merge of {_branches(verdict)} made on the forge and settle the ticket as merged"
    if verdict.kind is Kind.UNREADABLE:
        return f"would read the remote of {_branches(verdict)} again with bounded operational recovery"
    if (job := verdict.push) is not None:
        return _would_apply(verdict.ticket, job) if job.landed else "would recover automatically: the push failed"
    if drift := verdict.drift:
        return f"would recover automatically: {drift}"
    return f"would queue the push of {_branches(verdict)}"


def run(verdict: Verdict) -> str:
    if verdict.merged:
        return settle_merged(verdict.ticket, [head.request for head in verdict.merged])
    if verdict.kind is Kind.UNREADABLE:
        return _unreadable(verdict)
    if (job := verdict.push) is not None:
        if job.landed:
            return _apply(verdict.ticket, job)
        return _settle_published(verdict.ticket, job) or _ask(verdict, job.refusal)
    if drift := verdict.drift:
        return _ask(verdict, drift)
    requests = [push_job.Request(path=str(u.path), branch=u.branch, sha=u.sha) for u in verdict.checkouts]
    return f"queued the push of {_branches(verdict)} (job {push_job.queue(verdict.ticket.pk, requests)[:8]})"


def _settle_published(ticket: Ticket, job: push_job.PushJob) -> str:
    """A refused push whose branch the forge holds by now is done: its causes heal and the held phase is queued."""
    if not parks.settle_published(ticket, refused=job):
        return ""
    return f"job {job.id[:8]} was refused; the forge now holds every commit of its branch, so nothing is retried"


def cool_remote(verdict: Verdict) -> str:
    """A ticket waiting on its owner whose remote nobody could read asks the remote again only after the cooldown."""
    detail = _unreadable_detail(unreadable_reason(verdict.unreadable))
    return recovery.recover(verdict, "remote", detail, owner_waits=True)


def _unreadable(verdict: Verdict) -> str:
    """Retry the read, then investigate and park internally if the remote stays unreadable."""
    cause = verdict.reason
    return recovery.recover(
        verdict,
        "remote",
        _unreadable_detail(cause),
        retry=lambda: f"read the remote of {_branches(verdict)} again later: {cause}",
    )


def _unreadable_detail(cause: str) -> str:
    problem = one_sentence(f"The factory could not read the remote to see whether finished work was pushed: {cause}")
    return f"{problem}\n{cause}"


def _ask(verdict: Verdict, cause: str) -> str:
    problem = one_sentence(f"The factory could not push the finished work that a slot left behind: {cause}")
    source = "push" if verdict.push is not None else "checkout"
    waiting = bool(pr_open_hold(verdict.ticket))
    retry = recovery.ReadThenRetry(lambda: _push_retry(verdict))
    return recovery.recover(verdict, source, f"{problem}\n{cause}", retry=retry, owner_waits=waiting)


def _push_retry(verdict: Verdict) -> Callable[[], str]:
    """Read the checkouts and their remotes now; the returned step only queues the push."""
    if drift := verdict.drift:
        return lambda: f"checkout retry refused: {drift}"
    requests = [push_job.Request(path=str(u.path), branch=u.branch, sha=u.sha) for u in verdict.checkouts]
    if not requests:
        readings = [checkout.reading() for checkout in stranded.candidates().get(verdict.ticket.pk, [])]
        requests = [
            push_job.Request(path=str(u.path), branch=u.branch, sha=u.sha)
            for u in readings
            if isinstance(u, stranded.Unpushed) and not u.drift
        ]
    if not requests:
        return lambda: "push retry found no readable checkout"
    return lambda: f"queued push retry (job {push_job.queue(verdict.ticket.pk, requests)[:8]})"


def _would_apply(ticket: Ticket, job: push_job.PushJob) -> str:
    if _live_requests(job) is not None:
        return f"would mark job {job.id[:8]} done: the push added nothing to its merge request"
    found = merge_request_heads.carried(ticket, job.pushes)
    if found.carried:
        return f"would mark job {job.id[:8]} done: the open merge request already carries {_pushed(job)}"
    if found.unreadable:
        return f"would read the open merge request again: {found.unreadable}"
    return "would reopen the ticket: its branch is pushed"


def _live_requests(job: push_job.PushJob) -> list[forge_merged_lookup.MergedRequest] | None:
    """The merge request of every pushed branch at the head the push left, or ``None`` when any push added to it."""
    found = []
    for push in job.pushes:
        row = forge_merged_lookup.merged_request(push["path"], push["branch"]) or forge_merged_lookup.merged_request(
            push["path"], push["branch"], state="opened"
        )
        if row is None or row.get("sha") != push["pushed_sha"]:
            return None
        found.append(row)
    return found


@dataclass(frozen=True, slots=True)
class _Merge:
    """A merge the forge reports for one of the ticket's branches, and the ticket's own row of it, if it has one."""

    forge: ForgeMerge
    url: str
    row: PullRequest | None


def settle_merged(ticket: Ticket, requests: list[forge_merged_lookup.MergedRequest]) -> str:
    """Each merged request of the ticket's branches records itself, with who and when; the merge path settles it.

    A request the ticket records is marked merged; one a person opened is the request the work rides in (rule H's
    carrier), so it never becomes a pull request the factory delivered.
    """
    merges: list[_Merge] = []
    refused: list[str] = []
    for found in (_merge_of(ticket, row) for row in requests if row.get("state") == "merged"):
        if found is not None and (why := _not_its_merge(ticket, found)):
            refused.append(why)
        elif found is not None:
            merges.append(found)
    if not merges:
        return f"kept the ticket as it is: {'; '.join(refused)}" if refused else "kept the ticket as it is"
    kept = f"; not recorded: {'; '.join(refused)}" if refused else ""
    named = "; ".join(_named(merge.forge) for merge in merges)
    with transaction.atomic():
        for merge in merges:
            if merge.row is not None:
                merge.forge.record_rows(ticket)
        if has_open_merge_request(ticket):
            return f"recorded {named}{kept}; kept the ticket as it is: another pull request is still open"
        ForgeMerge.record_all(ticket, [merge.forge for merge in merges])
    # Only work no recorded request carries rides in a person's request; either way the merged request holds the issue.
    carried = all(merge.row is None for merge in merges)
    transitions = settle_merged_or_closed(
        url=merges[0].url, state=PrOpenState.MERGED, ticket_ids=[ticket.pk], carried_ids=[ticket.pk] if carried else ()
    )
    ticket.refresh_from_db()
    if ticket.state == Ticket.State.MERGED:
        return f"settled the ticket as merged on the forge's word: {named}{kept}"
    held = "; ".join(t.error or t.reason for t in transitions if t.ticket_id == ticket.pk) or "nothing moved it"
    return f"recorded {named}{kept}; the ticket stays {ticket.state}: {held}"


def _named(forge_merge: ForgeMerge) -> str:
    merger = f" by {forge_merge.merged_by}" if forge_merge.merged_by else ""
    return f"{forge_merge.ref.slug}!{forge_merge.ref.pr_id}{merger} at {forge_merge.merged_sha[:8]}"


def _not_its_merge(ticket: Ticket, merge: _Merge) -> str:
    ref = merge.forge.ref
    if ref in MergeVoid.objects.voided_refs():
        return f"the merge of {ref.slug}!{ref.pr_id} was voided"
    owner = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=merge.url)
    if owner is not None and owner.pk != ticket.pk:
        return f"{ref.slug}!{ref.pr_id} belongs to ticket {owner.pk}"
    return ""


def _merge_of(ticket: Ticket, merged: forge_merged_lookup.MergedRequest) -> _Merge | None:
    """The merge the forge's row reports, and the ticket's row of the same request (forge host, project, number)."""
    if (ref := forge_merged_lookup.request_ref(merged)) is None:
        return None
    row = PullRequest.objects.filter(ticket=ticket).of_request(ref).order_by("pk").first()
    forge_merge = ForgeMerge.of(ref, forge_merged_lookup.merge_state(merged))
    url = row.url if row is not None else str(merged.get("web_url") or "")
    return None if forge_merge is None else _Merge(forge_merge, url, row)


def _apply(ticket: Ticket, job: push_job.PushJob) -> str:
    """A landed push reopens the same review only while no merge request carries the work."""
    if (requests := _live_requests(job)) is not None:
        return _settle_unchanged_request(ticket, job, requests)
    found = merge_request_heads.carried(ticket, job.pushes)
    if found.unreadable:
        return f"none: the open merge request could not be read ({found.unreadable}); job {job.id[:8]} waits for a read"
    with transaction.atomic():
        ticket.refresh_from_db(from_queryset=Ticket.objects.select_for_update())
        if not job.owes_outcome(ticket):
            return f"none: the ticket no longer needs the outcome of job {job.id[:8]}"
        state = ticket.state
        if not found.carried:
            ticket.reopen_on_plan()
            ticket.save()
        push_job.mark_acted_on(ticket, job.id)
        _clear_recovery(ticket, parks.PUSH_CAUSES)
    notes = f" (recorded on the way: {job.notes})" if job.notes else ""
    if found.carried:
        return f"job {job.id[:8]} pushed {_pushed(job)}; the merge request carries it, the {state} ticket stays{notes}"
    heads = ", ".join(head[:8] for head in found.heads)
    head_note = f" (the open merge request head {heads} does not carry it)" if heads else ""
    return f"pushed by job {job.id[:8]}; reopened the {state} ticket{head_note}{notes}"


def _settle_unchanged_request(
    ticket: Ticket, job: push_job.PushJob, requests: list[forge_merged_lookup.MergedRequest]
) -> str:
    settled = settle_merged(ticket, requests)
    with transaction.atomic():
        push_job.mark_acted_on(ticket, job.id)
        _clear_recovery(ticket, parks.PUSH_CAUSES)
    return f"pushed by job {job.id[:8]}; the push added nothing to its merge request: {settled}"


def _pushed(job: push_job.PushJob) -> str:
    return ", ".join(push["pushed_sha"][:8] for push in job.pushes)


def _clear_recovery(ticket: Ticket, causes: tuple[str, ...]) -> None:
    """Work that succeeded again starts a later failure with a full budget."""
    if spent := [cause for cause in causes if cause in recovery.states(ticket)]:
        ticket.merge_extra(pop_keys=[(recovery.RECOVERY_KEY, cause) for cause in spent])


def _branches(verdict: Verdict) -> str:
    return ", ".join(u.branch for u in (*verdict.checkouts, *verdict.unreadable, *verdict.merged))
