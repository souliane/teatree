"""``t3 <overlay> ticket record-hand-merge`` — enter a merge a person did by hand; it never merges anything.

A :class:`HandMergeRecordCommands` mixin the ``ticket`` command inherits (the same MRO split as ``ReworkHoldCommands``).
"""

from dataclasses import dataclass
from typing import IO, Annotated, TypedDict, cast

import httpx
import typer
from django.db import transaction
from django.utils import timezone
from django_typer.management import TyperCommand, command

from teatree.core.backend_protocols import BackendResolutionError, PrOpenState
from teatree.core.hand_session import automated_actor
from teatree.core.machine_output import emit
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import HandMergeRecordError
from teatree.core.merge.forge_merge_record import ForgeMerge
from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models import MergeClear, MergeVoid, PullRequest, Ticket
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.git_sha import is_full_git_sha
from teatree.loop.scanners.board_reconcile import settle_merged_or_closed
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url


class HandMergeResult(TypedDict, total=False):
    ticket_id: int
    url: str
    merged_sha: str
    ticket_state: str
    changed: bool
    error: str


class HandMergeRefusedError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _HandMerge:
    ticket: Ticket
    url: str
    ref: PrRef
    merged_sha: str
    merged_by: str
    merged_at: str
    recorded_by: str


class HandMergeRecordCommands(TyperCommand):
    """The ``ticket record-hand-merge`` command, mounted via MRO inheritance."""

    @command(name="record-hand-merge")
    def record_hand_merge(
        self,
        ticket_id: int,
        mr_url: str,
        *,
        merged_sha: Annotated[str, typer.Option(help="The full commit sha the merge landed at.")] = "",
        by: Annotated[str, typer.Option(help="Who records it: their forge handle.")] = "",
        json_output: Annotated[bool, typer.Option("--json", help="Emit the outcome as JSON.")] = False,
    ) -> HandMergeResult:
        """Enter a merge done by hand once the forge bears it out; run it again and nothing changes."""
        result = _record(ticket_id, mr_url, merged_sha=merged_sha.lower(), by=by.strip())
        self.print_result = False
        emit(
            result,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=_human(result),
        )
        return result


def _record(ticket_id: int, mr_url: str, *, merged_sha: str, by: str) -> HandMergeResult:
    try:
        merge = _verified(ticket_id, mr_url, merged_sha=merged_sha, by=by)
        wrote = _write_record(merge)
    except (HandMergeRefusedError, HandMergeRecordError) as refused:
        return {"error": str(refused)}
    recorded = _record_on_ticket(merge)
    settled = settle_merged_or_closed(url=mr_url, state=PrOpenState.MERGED, ticket_ids=[merge.ticket.pk])
    merge.ticket.refresh_from_db()
    return {
        "ticket_id": merge.ticket.pk,
        "url": mr_url,
        "merged_sha": merged_sha,
        "ticket_state": str(merge.ticket.state),
        "changed": wrote or recorded or any(transition.applied for transition in settled),
    }


def _verified(ticket_id: int, mr_url: str, *, merged_sha: str, by: str) -> _HandMerge:
    if actor := automated_actor():
        msg = f"{actor} may not record a merge: run it from a hand session"
        raise HandMergeRefusedError(msg)
    ref = pr_ref_from_url(mr_url)
    if ref is None:
        msg = f"{mr_url} is not a merge request URL"
        raise HandMergeRefusedError(msg)
    if not is_full_git_sha(merged_sha):
        msg = "--merged-sha needs the full 40-hex commit sha the merge landed at"
        raise HandMergeRefusedError(msg)
    if not by:
        msg = "--by names who is recording the merge"
        raise HandMergeRefusedError(msg)
    ticket = Ticket.objects.filter(pk=ticket_id).first()
    if ticket is None:
        msg = f"Ticket {ticket_id} not found"
        raise HandMergeRefusedError(msg)
    owner = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=mr_url)
    if owner is None or owner.pk != ticket.pk:
        msg = f"{mr_url} belongs to {f'ticket {owner.pk}' if owner else 'no ticket'}, not ticket {ticket.pk}"
        raise HandMergeRefusedError(msg)
    if ref in MergeVoid.objects.voided_refs():
        msg = f"the merge of {mr_url} was voided"
        raise HandMergeRefusedError(msg)
    state = _require_merged_at(mr_url, ref, merged_sha)
    return _HandMerge(ticket, mr_url, ref, merged_sha, state.merger_at(merged_sha), state.merged_at.strip(), by)


def _require_merged_at(mr_url: str, ref: PrRef, merged_sha: str) -> PrMergeState:
    try:
        state = CodeHostQuery.for_ref(ref).pr_merge_state()
    except (BackendResolutionError, httpx.HTTPError, OSError) as unreadable:
        msg = f"the forge could not be read for {mr_url} ({type(unreadable).__name__})"
        raise HandMergeRefusedError(msg) from unreadable
    if not state.state:
        msg = f"the forge could not be read for {mr_url}"
        raise HandMergeRefusedError(msg)
    if not state.is_merged:
        msg = f"{mr_url} is {state.state} on the forge, not merged"
        raise HandMergeRefusedError(msg)
    if not state.has_merge_commit(merged_sha):
        msg = f"{merged_sha[:8]} is not the sha {mr_url} merged at"
        raise HandMergeRefusedError(msg)
    return state


def _write_record(merge: _HandMerge) -> bool:
    hook = get_overlay_for_ticket(merge.ticket).hand_merge_record
    if hook is None:
        msg = f"the overlay {merge.ticket.overlay} keeps no write record of a merge done by hand"
        raise HandMergeRecordError(msg)
    return bool(hook(merge.ref, merge.merged_sha, merge.recorded_by))


def _record_on_ticket(merge: _HandMerge) -> bool:
    forge_merge = ForgeMerge(merge.ref, merge.merged_sha, merged_by=merge.merged_by, merged_at=merge.merged_at)
    with transaction.atomic():
        marked = forge_merge.record_rows(merge.ticket, url=merge.url)
        written = forge_merge.record_on(
            merge.ticket,
            also={"actor_kind": MergeClear.ActorKind.HAND_SESSION.value},
            stamp={"recorded_by": merge.recorded_by, "recorded_at": timezone.now().isoformat()},
        )
    return bool(marked) or written


def _human(result: HandMergeResult) -> str:
    if "error" in result:
        return f"  record-hand-merge refused: {result['error']}\n"
    verdict = "recorded" if result["changed"] else "already recorded, nothing changed"
    return (
        f"  ticket {result['ticket_id']}: {verdict}; {result['url']} merged at {result['merged_sha'][:8]}, "
        f"the ticket is {result['ticket_state']}\n"
    )
