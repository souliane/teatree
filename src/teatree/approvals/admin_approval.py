"""A hand session approves a factory merge request in an admin's name, for one exact commit."""

import logging
from dataclasses import dataclass

import httpx

from teatree.approvals.authorizing_verdict import authorizing_verdict_at
from teatree.approvals.operator_identity import OperatorIdentity
from teatree.approvals.operator_merge_scope import OperatorRefusedError
from teatree.approvals.owner_approval import factory_policy_applies
from teatree.backends.gitlab.merge_request_approval import not_open_refusal
from teatree.cli.review.operator_approval import claim_publish_audit
from teatree.core.hand_session import automated_actor
from teatree.core.models import OnBehalfApproval, ReviewVerdict
from teatree.core.models.on_behalf_approval import OnBehalfApprovalError
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError, username
from teatree.git_sha import is_full_git_sha
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


class AdminApprovalRefusedError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class AdminApproval:
    url: str
    sha: str
    admin: str = ""

    def run(self) -> tuple[str, int]:
        """``(message, exit code)``; every refusal comes before the first write."""
        try:
            return self._approve()
        except (AdminApprovalRefusedError, OperatorRefusedError, OperatorRoleError, OnBehalfApprovalError) as refused:
            return str(refused), 1
        except (httpx.HTTPError, MergeRequestUnreadableError) as unreadable:
            logger.exception("admin approve: %s could not be read", self.url)
            return f"the merge request could not be read ({type(unreadable).__name__}); nothing written", 1

    def _approve(self) -> tuple[str, int]:
        if actor := automated_actor():
            msg = f"{actor} may not approve a merge request in an admin's name: run it from a hand session"
            raise AdminApprovalRefusedError(msg)
        ref = pr_ref_from_url(self.url)
        if ref is None or ref.host_kind != "gitlab":
            msg = f"{self.url} is not a GitLab merge request URL"
            raise AdminApprovalRefusedError(msg)
        sha = self.sha.lower()
        if not is_full_git_sha(sha):
            msg = "--sha needs the full 40-hex commit sha, never an abbreviation"
            raise AdminApprovalRefusedError(msg)
        if not self.admin and Operator.objects.admins().count() > 1:
            msg = "several admins are active, so --admin must name the one this approval acts for"
            raise AdminApprovalRefusedError(msg)
        admin = Operator.objects.named_admin(self.admin).gitlab_handle
        merge_request = GitLabMergeRequest.for_url(self.url)
        detail = merge_request.detail()
        review = self._checked(merge_request, detail, ref, sha, admin)
        operator = OperatorIdentity.resolve(merge_request, author=username(detail.get("author")), owner=admin)
        return self._claimed(operator, ref, review, sha, admin)

    @staticmethod
    def _checked(
        merge_request: GitLabMergeRequest, detail: RawAPIDict, ref: PrRef, sha: str, admin: str
    ) -> ReviewVerdict:
        if not_open_refusal(detail):
            msg = f"{ref.slug}!{ref.pr_id} is not open"
            raise AdminApprovalRefusedError(msg)
        live = str(detail.get("sha") or "").lower()
        if live != sha:
            msg = f"{sha[:8]} is not the live head {live[:8]} of {ref.slug}!{ref.pr_id}"
            raise AdminApprovalRefusedError(msg)
        if username(detail.get("author")).casefold() == admin.casefold():
            msg = f"{admin} is the author of {ref.slug}!{ref.pr_id}, so cannot approve it"
            raise AdminApprovalRefusedError(msg)
        if not factory_policy_applies(merge_request):
            msg = f"{ref.slug}!{ref.pr_id} is not a factory-authored merge request, which this command approves"
            raise AdminApprovalRefusedError(msg)
        review = authorizing_verdict_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=sha)
        if review is None:
            msg = f"there is no merge_safe cold review of {sha[:8]} recorded for {ref.slug}!{ref.pr_id}"
            raise AdminApprovalRefusedError(msg)
        return review

    @staticmethod
    def _claimed(
        operator: OperatorIdentity, ref: PrRef, review: ReviewVerdict, sha: str, admin: str
    ) -> tuple[str, int]:
        order = OnBehalfApproval.record(operator.merge_request.url, "approve", f"gitlab:{admin}")

        def write() -> tuple[str, int]:
            refusal = operator.approve(ref, review, sha)
            return (refusal, 1) if refusal else (f"OK approved {ref.slug}!{ref.pr_id} at {sha[:8]} as {admin}", 0)

        code = 1
        try:
            message, code = claim_publish_audit(order, write)
        finally:
            if code:
                order.delete()
        return message, code
