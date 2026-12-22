"""The owner's account as the scanner meets it: asked of the forge writer, which alone holds the person credential."""

import logging
from contextlib import AbstractContextManager
from dataclasses import dataclass

import httpx

from teatree.approvals.colleague_consent import RENOVATE_STANDING_DESIGN, ColleagueApproval
from teatree.approvals.operator_merge_scope import OperatorRefusedError
from teatree.approvals.owner_approval import factory_policy_applies, mr_authorship
from teatree.approvals.owner_merge import merger_login
from teatree.approvals.owner_receipts import signed
from teatree.approvals.person_act import writer_answer
from teatree.approvals.self_maintained import approving_as_operator
from teatree.backends.gitlab.merge_rpc import flag_squashed_anyway
from teatree.cli.review.on_behalf import check_on_behalf, publish_or_blocked
from teatree.core.backend_protocols import ForgeMergeResult, PrMessage
from teatree.core.forge_merge_result import forge_merge_result
from teatree.core.gates.privacy_gate import format_refusal, scan_outbound_text
from teatree.core.merge.bound_token import bound_merge_delegate
from teatree.core.models import ReviewVerdict
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError, notes, username
from teatree.forge_identity import Action, Refusal
from teatree.forge_identity import resolve as resolve_identity
from teatree.forge_writer.owner_request import MergeOptions, OwnerRequest, Verb
from teatree.forge_writer.receipt_seal import ReceiptSealError
from teatree.forge_writer.relay import (
    ForgeWriterNoAnswerError,
    ForgeWriterRefusedError,
    ForgeWriterRelay,
    ForgeWriterUnavailableError,
)
from teatree.forge_writes.bot_authored_repos import Authorship
from teatree.forge_writes.quick_actions import neutralize_quick_actions
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.loop.scanners.base import ScanSignal
from teatree.merge_critic.second_opinion import SecondOpinionHeldError, assert_not_blocked
from teatree.merge_gates.followup_signal import followup_signal
from teatree.ops.models import ForgeWrite
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)

_REFUSED_BY_THE_WRITER = "HTTP 422: refused by the forge writer"


@dataclass(frozen=True, slots=True)
class OperatorIdentity:
    merge_request: GitLabMergeRequest
    username: str
    relay: ForgeWriterRelay

    @classmethod
    def resolve(cls, merge_request: GitLabMergeRequest, *, author: str, owner: str) -> "OperatorIdentity":
        try:
            identity = resolve_identity(merge_request.slug, Action.APPROVE)
        except Refusal as refused:
            raise OperatorRefusedError(str(refused)) from refused
        relay = ForgeWriterRelay.for_venue()
        if relay is None:
            msg = (
                "could not establish an approving identity: the forge writer socket is not configured; nothing written"
            )
            raise OperatorRefusedError(msg)
        if identity.account.casefold() == author.casefold():
            msg = f"the approving account {identity.account!r} is the author of this merge request; nothing written"
            raise OperatorRefusedError(msg)
        if identity.account.casefold() != owner.casefold():
            msg = f"the approving account {identity.account!r} is not the owner {owner!r}; nothing was written"
            raise OperatorRefusedError(msg)
        return cls(merge_request, identity.account, relay)

    def approve(self, ref: PrRef, review: ReviewVerdict, head: str) -> str:
        """``""`` once the operator has approved, else why not; a refused posture leaves the forge untouched."""
        if not factory_policy_applies(self.merge_request):
            return self.approve_colleague(ref, head)
        with approving_as_operator(ref.slug):
            if blocked := check_on_behalf(ref.slug, ref.pr_id, "approve"):
                return blocked
            try:
                assert_not_blocked(target=f"{ref.slug}!{ref.pr_id}", action="approve", head=head, ticket=review.ticket)
            except SecondOpinionHeldError as held:
                return str(held)
            note, refusal = self._review_note(review, head)
            if refusal:
                return refusal
            try:
                request = signed(OwnerRequest(Verb.APPROVE, ref.slug, ref.pr_id, head, self.username, note=note))
            except ReceiptSealError as unsigned:
                return str(unsigned)
            message, exit_code = publish_or_blocked(ref.slug, ref.pr_id, "approve", lambda: self._publish(request))
        return "" if exit_code == 0 else message

    def approve_colleague(self, ref: PrRef, head: str) -> str:
        """``""`` once the owner approved a colleague's merge request through the writer at *head*, else why not.

        Only under a recorded owner consent, which the signed receipt names so the writer's ledger row carries it.
        """
        human_factory = mr_authorship(self.merge_request) is Authorship.HUMAN_AUTHORED
        approval = ColleagueApproval(
            ref.slug, ref.pr_id, self.username, human_factory=human_factory, url=self.merge_request.url
        )

        def post(consent: str) -> tuple[str, int]:
            try:
                request = signed(OwnerRequest(Verb.APPROVE, ref.slug, ref.pr_id, head, self.username), consent=consent)
            except ReceiptSealError as unsigned:
                return str(unsigned), 1
            return self._through_the_writer(request)

        return approval.run(post)

    def approve_product(self, ref: PrRef, head: str, order: OwnerGrant | None) -> str:
        """``""`` once the owner's approval of a product merge request is on *head*, else why not.

        The owner's recorded order is the consent, and a Renovate merge request has the standing one, so no posture asks
        again.
        """
        consent = f"owner grant {order.pk}" if order else RENOVATE_STANDING_DESIGN
        try:
            assert_not_blocked(target=f"{ref.slug}!{ref.pr_id}", action="approve", head=head)
            request = signed(OwnerRequest(Verb.APPROVE, ref.slug, ref.pr_id, head, self.username), consent=consent)
        except (SecondOpinionHeldError, ReceiptSealError) as refused:
            return str(refused)
        message, exit_code = self._through_the_writer(request)
        if exit_code:
            return message
        if order:
            OwnerGrantUse.objects.create(
                grant=order,
                gate=PRODUCT_APPROVAL_GATE,
                actor=self.username,
                subject=self.merge_request.url,
                verified=order.quote_found,
            )
        return ""

    def merging(self, slug: str) -> AbstractContextManager[None]:
        return bound_merge_delegate(slug, WriterMerge(self.relay, self.username), self.username)

    def merger_problem(self, merge_request: GitLabMergeRequest) -> str:
        merger = merger_login(merge_request.detail())
        return (
            ""
            if merger.casefold() == self.username.casefold()
            else f"merged by {merger or 'nobody'}, not the operator {self.username}"
        )

    def confirm_merger(self, merged: ScanSignal, merge_request: GitLabMergeRequest) -> ScanSignal:
        """*merged* naming the operator as the merger once the forge says so, else what the forge says instead."""
        if merged.kind != "factory_followup.merged":
            return merged
        try:
            problem = self.merger_problem(merge_request)
        except (httpx.HTTPError, MergeRequestUnreadableError):
            logger.exception("own MR merge: who merged %s could not be read back", merge_request.url)
            return ScanSignal(
                kind=merged.kind,
                summary=f"{merged.summary} (the merger could not be read back)",
                payload=merged.payload,
            )
        if problem:
            return followup_signal("merged_as_other", merge_request.url, problem)
        named = f"as the operator {self.username}"
        payload = {**merged.payload, "merged_by": self.username, "status": f"{merged.payload['status']} {named}"}
        return ScanSignal(kind=merged.kind, summary=f"{merged.summary} {named}", payload=payload)

    def _publish(self, request: OwnerRequest) -> tuple[str, int]:
        if not factory_policy_applies(self.merge_request):
            return "factory approval requires the registered repository and its declared author", 1
        return self._through_the_writer(request)

    def _through_the_writer(self, request: OwnerRequest) -> tuple[str, int]:
        return writer_answer(request, lambda: self.relay.owner_verb(request))

    def _review_note(self, review: ReviewVerdict, head: str) -> tuple[str, str]:
        if any(username(note.get("author")) == self.username for note in notes(self.merge_request.discussions())):
            return "", ""
        body = neutralize_quick_actions(
            f"Reviewed at {head[:8]}: the cold review ({review.reviewer_identity}, {review.blast_class}) and every "
            "merge gate passed; approving and merging for the factory."
        )
        refusal = scan_outbound_text(text=body, target_repo=self.merge_request.slug, forge="gitlab")
        return ("", format_refusal(refusal)) if refusal.refused else (body, "")


def _failed_merge(stderr: str) -> ForgeMergeResult:
    return ForgeMergeResult(returncode=1, stdout="", stderr=stderr, merged_sha="")


@dataclass(frozen=True, slots=True)
class WriterMerge:
    relay: ForgeWriterRelay
    account: str
    forge: str = "gitlab"

    def __call__(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage, squash: bool
    ) -> ForgeMergeResult:
        options = MergeOptions(message.as_text(), message.title, squash)
        try:
            asked = signed(
                OwnerRequest(Verb.MERGE, slug, pr_id, expected_head_oid, self.account, merge=options, forge=self.forge)
            )
        except ReceiptSealError as unsigned:
            return _failed_merge(str(unsigned))
        sent = ForgeWrite.objects.merge_relayed(slug=slug, pr_id=pr_id, account=self.account)
        try:
            result = self._relayed(asked)
        except ForgeWriterNoAnswerError as unanswered:
            sent.unanswered(str(unanswered))
            return _failed_merge(f"no answer came back, so the merge may have been made: {unanswered}")
        if result.returncode:
            sent.failed(result.stderr)
            return result
        sent.landed(project_id=None, project_path=slug, url="")
        return result if squash else flag_squashed_anyway(result, slug=slug, pr_id=pr_id)

    def _relayed(self, asked: OwnerRequest) -> ForgeMergeResult:
        try:
            response = self.relay.owner_verb(asked)
        except ForgeWriterRefusedError as refused:
            return _failed_merge(f"{_REFUSED_BY_THE_WRITER}: {refused}")
        except ForgeWriterNoAnswerError:
            raise
        except ForgeWriterUnavailableError as unreachable:
            return _failed_merge(f"the forge writer could not be reached ({type(unreachable).__name__}): {unreachable}")
        if response.status_code == httpx.codes.GATEWAY_TIMEOUT:
            msg = f"HTTP {response.status_code}: {response.text.strip()}"
            raise ForgeWriterNoAnswerError(msg)
        return forge_merge_result(response)
