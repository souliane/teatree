"""The author ticket a red own merge request's fix round belongs to, and whether a round may start on it."""

from typing import TYPE_CHECKING

from teatree.core.intake.mr_source import already_merged
from teatree.core.models import RedMrFixAttempt, Ticket
from teatree.loop.dispatch_gates import fix_kind_of
from teatree.loop.dispatch_tables import ActionPayload
from teatree.loop.own_mr_adoption import take_our_merge_request

if TYPE_CHECKING:
    from teatree.types import RawAPIDict


def fix_round_ticket(pr_url: str, payload: ActionPayload) -> Ticket | None:
    """The author ticket owning *pr_url*: the one the take makes, else the one a hold's DM names."""
    raw = payload.get("raw")
    item: RawAPIDict = raw if isinstance(raw, dict) else {}
    if already_merged(item):
        return None
    from teatree.core.review.held_head_round import fix_round_owner

    taken = take_our_merge_request(
        pr_url, raw=item, head=str(payload.get("head_sha") or ""), login=str(payload.get("forge_login") or "")
    )
    return taken or fix_round_owner(pr_url)


def debuggable(ticket: Ticket, payload: ActionPayload) -> bool:
    from teatree.core.review.held_head_round import fix_round_refusal

    ci_red = fix_kind_of(payload) == RedMrFixAttempt.Kind.CI_RED
    return not fix_round_refusal(ticket, ci_red=ci_red)
