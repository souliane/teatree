"""Settle a landing round from its carrier: one read of the combined head's checks, and a failing member taken out.

Once the carrier merged, each member is checked on the target before its receipt says it landed.
"""

from copy import deepcopy
from pathlib import Path

from django.utils import timezone

from teatree.config.repos_row import DeclaredRow
from teatree.core import forge_push
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.head_overlap import OpenHead, parse_carries, record_published_round
from teatree.core.merge.landing_round import (
    CONFLICTS_WITH_THE_ROUND,
    REBUILD_RETRY,
    RoundAssemblyError,
    reassemble_round,
)
from teatree.core.merge.landing_round_receipts import RECEIPTS_KEY, Outcome, Receipt, RoundReceipts
from teatree.core.modelkit.forge_readability import CHECKS_FAILED, CHECKS_UNREADABLE
from teatree.core.models import PullRequest, Ticket
from teatree.core.publishing.host import build_publish_host
from teatree.core.review.mr_text_publish import MrTextWriter
from teatree.core.worktree.clone_paths import matching_clone
from teatree.url_classify import pr_ref
from teatree.utils.git_run import run_with_status
from teatree.utils.pr_ref import PrRef
from teatree.utils.target_merge import fetch_target


class RoundSettleError(RuntimeError):
    pass


class RoundRebuildError(RoundSettleError):
    pass


def publish_round(url: str, carrier: Ticket, receipts: RoundReceipts) -> None:
    """Keep *receipts* on the carrier's ticket and publish its body from them, which declares the round."""
    receipts.save(carrier)
    live = MrTextWriter.owned(url, build_publish_host(url), carrier).publish_description(receipts.text())
    if not record_published_round(carrier_url=url, member_urls=parse_carries(live)):
        msg = f"{url} is open but no ticket tracks it, so its members are not frozen"
        raise RoundSettleError(msg)


def settle_rounds() -> list[str]:
    """What each round still carrying members did since it was last settled, one line each."""
    carriers = Ticket.objects.filter(extra__has_key=RECEIPTS_KEY).order_by("pk")
    return [line for carrier in carriers if (line := _settle(carrier))]


def rounds_carrying() -> bool:
    """Whether a round still carries members, read from the receipts its carriers keep."""
    carriers = Ticket.objects.filter(extra__has_key=RECEIPTS_KEY)
    return any((receipts := RoundReceipts.of(carrier)) is not None and receipts.carried for carrier in carriers)


def _settle(carrier: Ticket) -> str:
    receipts = RoundReceipts.of(carrier)
    request = PullRequest.objects.filter(ticket=carrier).order_by("-pk").first()
    if receipts is None or not receipts.carried or request is None or (ref := pr_ref(request.url)) is None:
        return ""
    query = CodeHostQuery.for_ref(ref)
    state = query.pr_merge_state()
    if state.is_merged:
        return _checked_on_target(carrier, request.url, ref, receipts)
    if state.state.upper() == "CLOSED":
        for receipt in receipts.carried:
            receipt.settle(Outcome.RELEASED, "the carrier closed without merging")
        receipts.save(carrier)
        return f"{request.url} closed without merging: its members are released"
    head = query.live_head_sha()
    verdict = query.required_checks_status(head_sha=head) if head else CHECKS_UNREADABLE
    if verdict != CHECKS_FAILED:
        waiting = f"the checks of its combined head {head or '(unread)'} are {verdict}"
    else:
        waiting = receipts.waits_at(head, timezone.now() - REBUILD_RETRY)
    if waiting:
        return f"{request.url}: {waiting}"
    untouched = deepcopy(receipts)
    try:
        return _isolated(carrier, request.url, receipts, head)
    except (RoundRebuildError, RoundAssemblyError) as failed:
        untouched.hold(head, str(failed), timezone.now())
        untouched.save(carrier)
        return f"{request.url}: held, {failed}"


def _checked_on_target(carrier: Ticket, url: str, ref: PrRef, receipts: RoundReceipts) -> str:
    target = f"origin/{receipts.target}"
    clone = matching_clone(ref.slug)
    if clone is None or not fetch_target(str(clone), target):
        return f"{url} merged; its members wait for a readable clone of {ref.slug} to be checked on {receipts.target}"
    for receipt in receipts.carried:
        if _already_in(str(clone), target, receipt.head):
            receipt.settle(Outcome.LANDED, f"its change is on {receipts.target}")
        else:
            receipt.settle(Outcome.MISSING, f"merging its head into {receipts.target} still changes the tree")
    receipts.save(carrier)
    return f"{url} merged: " + ", ".join(f"{receipt.url} {receipt.outcome}" for receipt in receipts.receipts)


def _already_in(repo: str, target: str, head: str) -> bool:
    merged = run_with_status(repo=repo, args=["merge-tree", "--write-tree", "--no-messages", target, head])
    tree = run_with_status(repo=repo, args=["rev-parse", f"{target}^{{tree}}"])
    return merged.returncode == 0 == tree.returncode and merged.stdout.split()[:1] == tree.stdout.split()


def _isolated(carrier: Ticket, url: str, receipts: RoundReceipts, head: str) -> str:
    if (ref := pr_ref(url)) is not None and DeclaredRow.colleagues_read(ref.slug, ref.host_kind):
        msg = f"{ref.slug} is read by colleagues: its round is never rebuilt"
        raise RoundRebuildError(msg)
    carried = receipts.carried
    failing = next((receipt for receipt in carried if _own_checks_fail(receipt)), carried[-1])
    failing.settle(Outcome.ISOLATED, f"the combined checks failed at {head}")
    receipts.acted(head)
    worktree = carrier.worktrees.order_by("-pk").first()
    if worktree is None:
        msg = f"{url} has no recorded checkout to rebuild without {failing.url}"
        raise RoundRebuildError(msg)
    rest = [OpenHead(pr_id=_number(receipt.url), sha=receipt.head) for receipt in carried if receipt is not failing]
    checkout = Path(worktree.checkout_path)
    assembly = reassemble_round(checkout, target=receipts.target, members=rest, branch=worktree.branch)
    conflicting = {head.pr_id for head in assembly.conflicted}
    for receipt in carried:
        if receipt.outcome == Outcome.CARRIED and _number(receipt.url) in conflicting:
            receipt.settle(Outcome.LEFT_OUT, CONFLICTS_WITH_THE_ROUND)
    if not assembly.merged:
        publish_round(url, carrier, receipts)
        return f"{url}: the combined checks failed at {head}; {failing.url} is taken out and nothing is left to carry"
    pushed = forge_push.push_branch(repo=checkout, branch=worktree.branch, replaces=head, ship_opens_pr=True)
    if not pushed.ok:
        msg = f"{url} was not rebuilt without {failing.url}: {pushed.detail}"
        raise RoundRebuildError(msg)
    publish_round(url, carrier, receipts)
    return f"{url}: the combined checks failed at {head}; {failing.url} is taken out and the round rebuilt"


def _own_checks_fail(receipt: Receipt) -> bool:
    member = pr_ref(receipt.url)
    query = CodeHostQuery.for_ref(member) if member is not None else None
    return query is not None and query.required_checks_status(head_sha=receipt.head) == CHECKS_FAILED


def _number(url: str) -> int:
    ref = pr_ref(url)
    return ref.pr_id if ref is not None else 0
