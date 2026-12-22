"""The receipt a person's act on a merge request carries to the writer, signed by the worker from its DB."""

import os
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx

from teatree.agent_sandbox.trust import TrustKeys
from teatree.approvals import admin_merge_approval, colleague_approval
from teatree.approvals.person_orders import ordering_people
from teatree.approvals.review_receipts import review_receipt, speaking_review_receipt, target_review_receipt
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.models import MergeClear, PullRequest, Ticket
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.forge_client.github_pull_request import GitHubPullRequest, request_at
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError
from teatree.forge_writer.owner_request import (
    ClearReceipt,
    ColleagueFacts,
    OwnerRequest,
    Receipts,
    SignedReceipt,
    Verb,
    is_product_repository,
)
from teatree.forge_writer.receipt_seal import FACTORY_VERSION, VERSION, Claim, ReceiptSealError, seal, signing_key
from teatree.merge_gates.merge_e2e import e2e_at_merge
from teatree.source_activity.actors import ForgeActors
from teatree.utils.forge import forge_from_remote, pull_request_url
from teatree.utils.gitlab_project_path import canonical_project_path

if TYPE_CHECKING:
    from teatree.types import RawAPIDict

# Signed for each verb as it is asked, so it only has to outlive one round trip to the writer.
RECEIPT_LIFETIME_SECONDS = 300


def stored_receipts(project: str, iid: int, head: str, colleague: ColleagueFacts | None = None) -> Receipts:
    """What the control DB holds at *head*: a merge_safe verdict, the author facts and a factory repo's clearance."""
    colleague = colleague or _colleague(pull_request_url("gitlab", project, iid), head, "", Verb.APPROVE)
    if is_product_repository(project):
        return Receipts(speaking_review_receipt(project, iid, head), colleague=colleague)
    return Receipts(review_receipt(project, iid, head), _clear(project, iid, head), colleague)


def signed(
    asked: OwnerRequest, *, consent: str = "", exact_review: bool = False, clock: Callable[[], float] = time.time
) -> OwnerRequest:
    """*asked* with the receipt the worker signs for exactly its act, its head and its free text."""
    path, head = canonical_project_path(asked.project) or asked.project, asked.head.lower()
    url = pull_request_url(asked.forge, path, asked.iid)
    receipts = stored_receipts(path, asked.iid, head, _colleague(url, head, consent, asked.verb))
    if exact_review:
        receipts = replace(receipts, review=target_review_receipt(url, head))
    if asked.verb is Verb.MERGE:
        _require_the_changed_specs_ran(url, head)
        approval = admin_merge_approval.admin_approval_at_head(path, asked.iid, head, forge=asked.forge)
        receipts = replace(receipts, admin_approval=approval)
    expires_at = int(clock()) + RECEIPT_LIFETIME_SECONDS
    claim = Claim(path, asked.iid, head, expires_at, asked.verb.value, asked.sealed_text, asked.forge)
    return replace(asked, receipt=_sealed(receipts, claim))


def _read(url: str) -> tuple[GitLabMergeRequest | GitHubPullRequest, "RawAPIDict"]:
    """The merge request and its detail; a failed read is unreadable in the same words as a missing login."""
    try:
        pull_request = request_at(url)
        return pull_request, pull_request.detail()
    except (httpx.HTTPError, ValueError) as exc:
        raise MergeRequestUnreadableError(url, "merge request") from exc


def _require_the_changed_specs_ran(url: str, head: str) -> None:
    try:
        pull_request = request_at(url)
    except MergeRequestUnreadableError as exc:
        msg = f"{exc}, so no merge receipt was signed"
        raise ReceiptSealError(msg) from exc
    ticket = resolve_gated_ticket(slug=pull_request.slug, pr_id=pull_request.iid)
    outcome = e2e_at_merge(pull_request, head, ticket)
    if outcome.refusal:
        msg = f"{outcome.refusal} (no merge receipt was signed)"
        raise ReceiptSealError(msg)


def _sealed(receipts: Receipts, claim: Claim) -> SignedReceipt:
    key = signing_key(TrustKeys.from_env(os.environ).private)
    version = VERSION if is_product_repository(claim.project) else FACTORY_VERSION
    return seal(receipts, claim, key, version=version)


def _colleague(url: str, head: str, consent: str, verb: Verb) -> ColleagueFacts:
    try:
        pull_request, detail = _read(url)
        counted = _counted(pull_request, head) if verb is Verb.MERGE else ()
    except MergeRequestUnreadableError as exc:
        msg = f"{exc}, so no receipt was signed"
        raise ReceiptSealError(msg) from exc
    project, iid = pull_request.slug, pull_request.iid
    ticket = PullRequest.objects.owning_ticket(slug=project, pr_id=iid)
    delivering = ticket.pk if ticket is not None and ticket.role == Ticket.Role.AUTHOR else None
    rule = colleague_approval.approval_rule(url, detail)
    ordered = f"owner grant {rule.order.pk}" if rule.order else ""
    factory = tuple(sorted(ForgeActors.for_url(url).factory))
    orders = ordering_people(
        canonical_on_behalf_target(f"{project}!{iid}", forge=forge_from_remote(url)), verb.order_action
    )
    return ColleagueFacts(factory, delivering, consent, rule.renovate, ordered, counted, orders)


def _counted(pull_request: GitLabMergeRequest | GitHubPullRequest, head: str) -> tuple[str, ...]:
    """The approvers the worker's own read counts at *head*, signed so the writer counts only those it also reads."""
    if isinstance(pull_request, GitHubPullRequest):
        return ()
    try:
        return tuple(sorted(colleague_approval.counted_approvers_at(pull_request, head)))
    except (httpx.HTTPError, ValueError) as exc:
        raise MergeRequestUnreadableError(pull_request.url, "approvals") from exc


def _clear(project: str, iid: int, head: str) -> ClearReceipt | None:
    rows = MergeClear.objects.filter(slug__iexact=project.strip(), pr_id=iid, reviewed_sha__iexact=head)
    clear = next((row for row in rows.order_by("-pk") if row.is_actionable()), None)
    return None if clear is None else ClearReceipt(clear.pk, head, live=True)
