"""Approval publishing through the ticket requester's OAuth grant."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.backends.gitlab.merge_request_approval import MergeRequestNotOpenError, not_open_refusal
from teatree.cli.review.approval import identity_has_reviewed
from teatree.cli.review.audit import gitlab_mr_url
from teatree.cli.review.post_impl import _merge_request, approve_impl, unapprove_impl
from teatree.cli.review.review_readback import ReviewArtifactNotVerifiedError
from teatree.core.models import OnBehalfApproval, OnBehalfAudit, OperatorIdentity
from teatree.core.models.on_behalf_consent import Consent, person_of
from teatree.core.models.operator_identity import canonical_operator_key
from teatree.core.operator_auth.dashboard_roles import may_use_forge_account
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.core.review.review_flow_state import approval_review
from teatree.git_sha import is_full_git_sha
from teatree.utils.forge import FORGES

if TYPE_CHECKING:
    from teatree.cli.review.service import ReviewService


@dataclass(frozen=True)
class OperatorApprover:
    consent_key: str
    forge_key: str
    consent: OnBehalfApproval | None = None


def _same_operator(approver: OperatorApprover) -> bool:
    if approver.consent_key == approver.forge_key:
        return True
    try:
        if canonical_operator_key(approver.forge_key).split(":", 1)[0] not in FORGES:
            return False
        consent = OperatorIdentity.objects.of(approver.consent_key)
        forge = OperatorIdentity.objects.of(approver.forge_key)
    except ValueError:
        return False
    return (
        consent is not None
        and forge is not None
        and consent.user_id == forge.user_id
        and may_use_forge_account(consent.user)
    )


def _reviewed(service: "ReviewService", repo: str, mr: int) -> tuple[str, int] | None:
    encoded = repo.replace("/", "%2F")
    reviewed, error = identity_has_reviewed(service.api, encoded, mr)
    if error:
        return error, 1
    if not reviewed:
        return (
            f"Refusing to approve !{mr}: review before approve — publish a review note from your identity first."
        ), 1
    return None


def _checked_head(service: "ReviewService", repo: str, mr: int) -> str:
    detail = _merge_request(service.api, repo.replace("/", "%2F"), mr)
    if reason := not_open_refusal(detail):
        raise ForgeHeadUnreadableError(reason)
    head = str(detail.get("sha") or "")
    if not is_full_git_sha(head):
        message = f"{repo}!{mr} names no full head commit"
        raise ForgeHeadUnreadableError(message)
    approval_review(gitlab_mr_url(service.base_url, repo, mr), head, base_url=service.base_url)
    return head


def identity_refusal(approver: OperatorApprover, actual_key: str) -> str:
    if actual_key == approver.forge_key or _same_operator(OperatorApprover(approver.consent_key, actual_key)):
        return ""
    return f"OAuth grant identity does not match requester {approver.consent_key}"


def _approval_preflight(
    service: "ReviewService", repo: str, mr: int, action: str, approver: OperatorApprover
) -> OnBehalfApproval | tuple[str, int]:
    target = gitlab_mr_url(service.base_url, repo, mr)
    if not service.oauth:
        return "OAuth grant required for operator approval", 1
    if not _same_operator(approver):
        return "operator approval identities belong to different users", 1
    approval = approver.consent or Consent.select(approver.consent_key, target, action)
    if (
        approval is None
        or person_of(approval.approver_id) != person_of(approver.consent_key)
        or not approval.matches(target, action)
    ):
        return f"No consent from {approver.consent_key} for {action} on {target}", 1
    if refusal := identity_refusal(approver, f"gitlab:{service.api.current_username().casefold()}"):
        return refusal, 1
    if action == "approve":
        refusal = _reviewed(service, repo, mr)
        if refusal:
            return refusal
    return approval


def claim_publish_audit(approval: OnBehalfApproval, write: Callable[[], tuple[str, int]]) -> tuple[str, int]:
    if not Consent.claim(approval):
        return f"No consent from {approval.approver_id} for {approval.action} on {approval.target}", 1
    try:
        result = write()
    except ReviewArtifactNotVerifiedError as error:
        Consent.give_back(approval)
        return str(error), 1
    except Exception:
        Consent.give_back(approval)
        raise
    if result[1]:
        Consent.give_back(approval)
        return result
    OnBehalfAudit.objects.create(
        approval=approval, target=approval.target, action=approval.action, approver_id=approval.approver_id
    )
    return result


def publish_operator_approval(
    service: "ReviewService", repo: str, mr: int, action: str, approver_key: str | OperatorApprover
) -> tuple[str, int]:
    encoded = repo.replace("/", "%2F")
    approver = (
        approver_key if isinstance(approver_key, OperatorApprover) else OperatorApprover(approver_key, approver_key)
    )
    preflight = _approval_preflight(service, repo, mr, action, approver)
    if isinstance(preflight, tuple):
        return preflight
    if action != "approve":
        return claim_publish_audit(preflight, lambda: unapprove_impl(service, repo, mr, encoded=encoded))
    try:
        offered = (overlay.second_opinion for overlay in get_all_overlays().values())
        second_opinion = next(filter(None, offered), None)
    except ImproperlyConfigured:
        return "the overlay registry is unreadable, so the second opinion cannot be judged", 1
    if second_opinion is not None and (refusal := second_opinion.refusal(f"{repo}!{mr}", action)):
        return refusal, 1
    try:
        head = _checked_head(service, repo, mr)
    except (ForgeHeadUnreadableError, MergeRequestNotOpenError) as refused:
        return str(refused), 1
    return claim_publish_audit(preflight, lambda: approve_impl(service, repo, mr, encoded=encoded, head=head))
