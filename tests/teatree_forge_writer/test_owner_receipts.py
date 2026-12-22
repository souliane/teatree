"""What the worker finds in its control DB for a merge request at a head, and the receipt it signs for the writer."""

import json
import re
import time
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox.trust import DEFAULT_PUBLIC_KEY as TRUST_PUBLIC_KEY
from teatree.approvals.owner_receipts import RECEIPT_LIFETIME_SECONDS, signed, stored_receipts
from teatree.core.models import ConfigSetting, MergeClear, OnBehalfApproval, PullRequest, ReviewVerdict, Ticket
from teatree.core.models.operator_identity import OperatorIdentity, verified_identity
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError
from teatree.forge_writer.owner_gate import HeadGates, LiveMergeRequest
from teatree.forge_writer.owner_request import (
    MERGE_SAFE,
    ClearReceipt,
    ColleagueFacts,
    MergeOptions,
    OwnerRequest,
    Receipts,
    ReviewReceipt,
    SignedReceipt,
    Verb,
)
from teatree.forge_writer.receipt_seal import (
    DEFAULT_PUBLIC_KEY,
    FACTORY_VERSION,
    VERSION,
    ReceiptCheck,
    ReceiptRefusedError,
    ReceiptSealError,
)
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.types import RawAPIDict
from tests._admin_merge_kit import list_colleagues
from tests._fake_gitlab_merge_request import AFTER_PUSH, HEAD, FakeMergeRequest, approval
from tests._owner_verb_kit import (
    BOT,
    COLLEAGUE,
    FACTORY,
    OWNER,
    PRODUCT,
    REVIEW,
    cold_review,
    issued_clear,
    readable_merge_requests,
    receipt_keys,
    request,
)
from tests._source_activity_kit import factory_logins_declared

IID = 593
OLDER_HEAD = "b" * 40
EMPTY_LIVE = LiveMergeRequest(
    {"state": "opened", "draft": False, "sha": HEAD, "author": {"username": BOT}}, [], [], {}, []
)


def _signed(
    project: str, verb: Verb = Verb.APPROVE, *, head: str = HEAD, consent: str = "", note: str = ""
) -> SignedReceipt:
    asked = signed(OwnerRequest(verb, project, IID, head, OWNER, note=note), consent=consent, clock=lambda: NOW)
    assert asked.receipt is not None
    return asked.receipt


def _opened(public: Path, receipt: SignedReceipt, project: str, verb: Verb = Verb.APPROVE, note: str = "") -> Receipts:
    asked = OwnerRequest(verb, project, IID, HEAD, OWNER, receipt, note=note)
    return ReceiptCheck(public, NOW).opened(asked)


@pytest.fixture(autouse=True)
def _the_worker_reads_each_merge_request() -> Generator[None]:
    with readable_merge_requests():
        yield


def _gates(project: str = FACTORY, head: str = HEAD) -> str:
    stored = stored_receipts(project, IID, head)
    return HeadGates(EMPTY_LIVE, request(iid=IID), "the-owner", stored).first_refusal()


class TestTheReviewVerdictTheWorkerSigns(TestCase):
    def test_a_merge_safe_verdict_at_the_head_is_found_with_its_reviewer(self) -> None:
        stored = cold_review(IID)

        found = stored_receipts(FACTORY, IID, HEAD).review

        assert found is not None
        assert (found.id, found.verdict, found.head, found.reviewer) == (
            stored.pk,
            MERGE_SAFE,
            HEAD,
            REVIEW.reviewer,
        )

    def test_a_merge_request_with_no_stored_verdict_has_no_review_whatever_a_request_carries(self) -> None:
        assert stored_receipts(FACTORY, IID, HEAD).review is None
        assert "no merge_safe cold review" in _gates()

    def test_a_verdict_stored_for_an_older_head_does_not_cover_the_live_head(self) -> None:
        ReviewVerdict.objects.create(
            pr_id=IID,
            slug=FACTORY,
            reviewed_sha=OLDER_HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity=REVIEW.reviewer,
            blast_class="logic",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
        )

        assert stored_receipts(FACTORY, IID, HEAD).review is None
        assert "no merge_safe cold review" in _gates()

    def test_a_verdict_of_another_merge_request_does_not_cover_this_one(self) -> None:
        cold_review(IID + 1)

        assert stored_receipts(FACTORY, IID, HEAD).review is None

    def test_a_verdict_by_the_author_is_stored_but_refused_as_the_makers_own(self) -> None:
        ReviewVerdict.objects.create(
            pr_id=IID,
            slug=FACTORY,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity=BOT,
            blast_class="logic",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
        )
        issued_clear(IID)

        assert f"the reviewer {BOT} is the maker of this change" in _gates()

    def test_a_standing_hold_at_the_head_leaves_no_review(self) -> None:
        cold_review(IID)
        ReviewVerdict.objects.create(
            pr_id=IID,
            slug=FACTORY,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity="another-cold-reviewer",
            blast_class="logic",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
        )

        assert stored_receipts(FACTORY, IID, HEAD).review is None


class TestTheClearanceTheWorkerSigns(TestCase):
    def test_an_unspent_clearance_at_the_head_is_found(self) -> None:
        stored = issued_clear(IID)

        found = stored_receipts(FACTORY, IID, HEAD).clear

        assert found is not None
        assert (found.id, found.head, found.live) == (stored.pk, HEAD, True)

    def test_a_merge_request_with_no_stored_clearance_has_none_whatever_a_request_carries(self) -> None:
        cold_review(IID)

        assert stored_receipts(FACTORY, IID, HEAD).clear is None
        assert "no live clearance" in _gates()

    def test_a_spent_clearance_is_not_live(self) -> None:
        spent = issued_clear(IID)
        spent.consumed_at = timezone.now()
        spent.save()

        assert stored_receipts(FACTORY, IID, HEAD).clear is None

    def test_a_clearance_for_an_older_head_does_not_cover_the_live_head(self) -> None:
        MergeClear.objects.create(
            pr_id=IID,
            slug=FACTORY,
            reviewed_sha=OLDER_HEAD,
            reviewer_identity=REVIEW.reviewer,
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

        assert stored_receipts(FACTORY, IID, HEAD).clear is None

    def test_a_review_and_a_clearance_at_the_head_pass_the_head_gates_that_read_them(self) -> None:
        cold_review(IID)
        issued_clear(IID)

        assert _gates() == "CI at c0ffee12 is absent, not green"


NOW = 1_800_000_000.0


class _ReadablePullRequest(GitHubPullRequest):
    """The worker's read of an open GitHub pull request at the head, authored by the factory, changing no spec."""

    @classmethod
    def for_url(cls, url: str) -> "_ReadablePullRequest":
        project, _, number = url.removeprefix("https://github.com/").partition("/pull/")
        return cls(url, project or FACTORY, int(number) if number.isdecimal() else IID, token="")

    def detail(self) -> RawAPIDict:
        return {
            "state": "opened",
            "draft": False,
            "sha": HEAD,
            "author": {"username": BOT, "type": "User"},
            "web_url": self.url,
        }

    @staticmethod
    def changes() -> list[RawAPIDict]:
        return []

    @staticmethod
    def approvers_at(head: str) -> set[str]:
        del head
        return set()


class TestTheReceiptTheWorkerSigns(TestCase):
    def setUp(self) -> None:
        self.private, self.public = self.enterContext(receipt_keys())
        list_colleagues([COLLEAGUE])

    def test_the_writer_opens_what_the_worker_signed_at_the_head_and_finds_the_stored_rows(self) -> None:
        review, clear = cold_review(IID), issued_clear(IID)

        receipt = _signed(f"{FACTORY.upper()}.git", head=HEAD.upper())

        opened = _opened(self.public, receipt, FACTORY)
        assert opened == Receipts(
            ReviewReceipt(review.pk, MERGE_SAFE, HEAD, REVIEW.reviewer),
            ClearReceipt(clear.pk, HEAD, live=True),
            ColleagueFacts((), None),
        )
        assert json.loads(receipt.payload)["expires_at"] == int(NOW) + RECEIPT_LIFETIME_SECONDS

    def test_a_merge_request_with_nothing_stored_is_signed_as_empty_so_the_writer_refuses_it_by_its_gate(self) -> None:
        receipt = _signed(FACTORY)

        opened = _opened(self.public, receipt, FACTORY)
        assert opened == Receipts(None, None, ColleagueFacts((), None))

    def test_a_receipt_signed_for_one_forge_does_not_open_for_the_same_path_on_the_other(self) -> None:
        receipt = _signed(FACTORY)
        asked = OwnerRequest(Verb.APPROVE, FACTORY, IID, HEAD, OWNER, receipt, forge="github")

        assert json.loads(receipt.payload)["forge"] == "gitlab"
        with pytest.raises(ReceiptRefusedError, match="the receipt is for gitlab, not github"):
            ReceiptCheck(self.public, NOW).opened(asked)

    def test_a_github_merge_is_signed_from_the_pull_request_and_opens_for_github(self) -> None:
        review, clear = cold_review(IID), issued_clear(IID)
        asked = OwnerRequest(Verb.MERGE, FACTORY, IID, HEAD, OWNER, forge="github")

        with patch.object(GitHubPullRequest, "for_url", _ReadablePullRequest.for_url):
            sealed = signed(asked, clock=lambda: NOW)

        assert sealed.receipt is not None
        assert json.loads(sealed.receipt.payload)["forge"] == "github"
        opened = ReceiptCheck(self.public, NOW).opened(sealed)
        assert (opened.review, opened.clear) == (
            ReviewReceipt(review.pk, MERGE_SAFE, HEAD, REVIEW.reviewer),
            ClearReceipt(clear.pk, HEAD, live=True),
        )

    def test_a_github_pull_request_the_worker_cannot_read_gets_no_receipt_and_nothing_is_sent(self) -> None:
        unreadable = MergeRequestUnreadableError(f"https://github.com/{FACTORY}/pull/{IID}", "reading login")
        asked = OwnerRequest(Verb.MERGE, FACTORY, IID, HEAD, OWNER, forge="github")

        with (
            patch.object(GitHubPullRequest, "for_url", side_effect=unreadable),
            pytest.raises(ReceiptSealError, match="no receipt was signed"),
        ):
            signed(asked, clock=lambda: NOW)

    def test_a_factory_receipt_carries_the_version_only_a_writer_that_reads_author_facts_opens(self) -> None:
        receipt = _signed(FACTORY)

        assert json.loads(receipt.payload)["version"] == FACTORY_VERSION

    def test_a_product_receipt_keeps_the_first_version(self) -> None:
        receipt = _signed(PRODUCT)

        assert json.loads(receipt.payload)["version"] == VERSION

    def test_a_worker_without_its_key_signs_nothing_and_names_why(self) -> None:
        self.private.unlink()

        with pytest.raises(ReceiptSealError, match=r"the worker.s receipt key at .* cannot be read"):
            _signed(FACTORY)


def test_the_writer_looks_for_the_public_half_where_init_puts_the_workers_trust_key() -> None:
    assert Path(DEFAULT_PUBLIC_KEY) == Path(TRUST_PUBLIC_KEY)


PRODUCT_URL = f"https://gitlab.com/{PRODUCT}/-/merge_requests/{IID}"


class TestTheColleagueReviewTheWorkerSignsOnAProductRepository(TestCase):
    def test_the_speaking_merge_safe_verdict_at_the_head_is_the_review_and_no_clearance_is_read(self) -> None:
        stored = cold_review(IID, project=PRODUCT)
        issued_clear(IID, project=PRODUCT)

        found = stored_receipts(PRODUCT, IID, HEAD)

        assert found.review is not None
        assert (found.review.id, found.review.verdict, found.review.reviewer) == (
            stored.pk,
            MERGE_SAFE,
            REVIEW.reviewer,
        )
        assert found.clear is None

    def test_a_standing_hold_at_the_head_speaks_over_an_earlier_pass_and_leaves_no_review(self) -> None:
        cold_review(IID, project=PRODUCT)
        ReviewVerdict.objects.create(
            pr_id=IID,
            slug=PRODUCT,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity="another-reviewer",
            blast_class="logic",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
        )

        assert stored_receipts(PRODUCT, IID, HEAD).review is None


def _delivering() -> int | None:
    colleague = stored_receipts(PRODUCT, IID, HEAD).colleague
    assert colleague is not None
    return colleague.delivering_ticket


class TestTheFactoryTicketTheWorkerSigns(TestCase):
    def _ticket_with_the_merge_request(self, role: str) -> Ticket:
        ticket = Ticket.objects.create(overlay="t3-teatree", role=role, issue_url=f"{PRODUCT_URL}-ticket-{role}")
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=PRODUCT_URL, repo=PRODUCT, iid=str(IID))
        return ticket

    def test_an_author_ticket_that_owns_the_merge_request_is_found(self) -> None:
        ticket = self._ticket_with_the_merge_request(Ticket.Role.AUTHOR)

        assert _delivering() == ticket.pk

    def test_a_reviewer_ticket_is_not_a_delivering_ticket(self) -> None:
        self._ticket_with_the_merge_request(Ticket.Role.REVIEWER)

        assert _delivering() is None

    def test_a_merge_request_no_ticket_records_has_no_delivering_ticket(self) -> None:
        assert _delivering() is None


class TestTheAuthorFactsTheWorkerSignsOnAProductRepository(TestCase):
    def setUp(self) -> None:
        self.private, self.public = self.enterContext(receipt_keys())
        list_colleagues([COLLEAGUE])

    def test_the_declared_factory_logins_and_the_delivering_ticket_reach_the_writer_signed(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, issue_url=f"{PRODUCT_URL}-ticket")
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=PRODUCT_URL, repo=PRODUCT, iid=str(IID))
        with factory_logins_declared({"gitlab.com": [BOT]}):
            receipt = _signed(PRODUCT)

        opened = _opened(self.public, receipt, PRODUCT)

        assert opened.colleague == ColleagueFacts((BOT,), ticket.pk)
        assert opened.clear is None

    def test_a_factory_merge_request_carries_the_declared_factory_logins_and_the_consent_beside_its_clearance(
        self,
    ) -> None:
        clear = issued_clear(IID)
        with factory_logins_declared({"gitlab.com": [BOT]}):
            receipt = _signed(FACTORY, consent="owner grant 7")

        opened = _opened(self.public, receipt, FACTORY)

        assert opened.colleague == ColleagueFacts((BOT,), None, "owner grant 7")
        assert opened.clear == ClearReceipt(clear.pk, HEAD, live=True)


def _order_naming(url: str) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="approve and merge it",
        source="slack:D1:1.000100",
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=url),
        witness=GrantWitness(quote_found=True),
    )


class TestTheApprovalRuleTheWorkerSigns(TestCase):
    def setUp(self) -> None:
        self.private, self.public = self.enterContext(receipt_keys())
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle=OWNER, slack_id="U-OWNER", role=OperatorRole.ADMIN, holds_merge_pool=True)
        list_colleagues([COLLEAGUE, BOT, "an-admin"])

    def _facts(self) -> ColleagueFacts:
        receipt = _signed(PRODUCT)
        opened = _opened(self.public, receipt, PRODUCT)
        assert opened.colleague is not None
        return opened.colleague

    def test_an_ordinary_merge_request_is_signed_as_not_renovates(self) -> None:
        assert self._facts().renovate is False

    def test_a_merge_is_signed_with_the_approvers_the_worker_reads_at_the_head_but_us_and_the_author(self) -> None:
        approved = [approval(login, AFTER_PUSH) for login in (COLLEAGUE, OWNER, BOT, "the-author", "a-stranger")]
        live = FakeMergeRequest(PRODUCT_URL, author="the-author", approvers=approved)

        with patch.object(GitLabMergeRequest, "for_url", return_value=live):
            receipt = _signed(PRODUCT, Verb.MERGE)

        opened = _opened(self.public, receipt, PRODUCT, Verb.MERGE)
        assert opened.colleague is not None
        assert opened.colleague.counted_approvers == (COLLEAGUE, "a-stranger")

    def test_an_order_naming_the_merge_request_is_signed_and_one_naming_another_one_is_not(self) -> None:
        _order_naming(f"https://gitlab.com/{PRODUCT}/-/merge_requests/{IID + 1}")
        assert self._facts().owner_order == ""

        grant = _order_naming(PRODUCT_URL)

        assert self._facts().owner_order == f"owner grant {grant.pk}"

    def test_a_renovate_merge_request_is_signed_as_renovates_with_no_order(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])
        _order_naming(PRODUCT_URL)
        renovate = FakeMergeRequest(PRODUCT_URL, author="group_1_bot_abc", bot=True, source_branch="renovate/x")

        with patch.object(GitLabMergeRequest, "for_url", return_value=renovate):
            facts = self._facts()

        assert facts.renovate is True
        assert facts.owner_order == ""


def register_gitlab_person(handle: str, *, slack_id: str = "") -> None:
    user = get_user_model().objects.create(username=handle)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle)
    if slack_id:
        OperatorIdentity.objects.create(user=user, platform="slack", handle=slack_id)


class TestTheOrdersTheWorkerSigns(TestCase):
    def setUp(self) -> None:
        self.private, self.public = self.enterContext(receipt_keys())
        self.target = f"{FACTORY}!{IID}"
        register_gitlab_person("a-person", slack_id="U-PERSON")
        register_gitlab_person("another-person")

    def _ordered_by(self, receipt: SignedReceipt, verb: Verb = Verb.APPROVE, note: str = "") -> tuple[str, ...]:
        opened = _opened(self.public, receipt, FACTORY, verb, note)
        assert opened.colleague is not None
        return opened.colleague.ordered_by

    def _note(self) -> tuple[str, ...]:
        return self._ordered_by(_signed(FACTORY, Verb.NOTE, note="A finding."), Verb.NOTE, "A finding.")

    def test_the_verified_person_s_own_order_for_that_verb_is_signed_in_any_spelling_of_them(self) -> None:
        OnBehalfApproval.record(self.target, "post_comment", "slack:U-PERSON")
        OnBehalfApproval.record(self.target, "approve", "gitlab:a-person")
        OnBehalfApproval.record(f"{FACTORY}!{IID + 1}", "merge", "gitlab:a-person")

        with verified_identity("slack:U-PERSON"):
            assert self._note() == ("gitlab:a-person",)
            assert self._ordered_by(_signed(FACTORY)) == ("gitlab:a-person",)
            merge = _signed(FACTORY, Verb.MERGE)
            assert self._ordered_by(merge, Verb.MERGE) == ()

    def test_a_person_s_merge_order_on_a_github_pull_request_is_signed_into_its_receipt(self) -> None:
        project = "example-team/example-factory"
        OnBehalfApproval.record(f"https://github.com/{project}/pull/{IID}", "merge", "gitlab:a-person")
        asked = OwnerRequest(Verb.MERGE, project, IID, HEAD, OWNER, forge="github")

        with (
            verified_identity("gitlab:a-person"),
            patch.object(GitHubPullRequest, "for_url", _ReadablePullRequest.for_url),
        ):
            sealed = signed(asked, clock=lambda: NOW)

        opened = ReceiptCheck(self.public, NOW).opened(sealed)
        assert opened.colleague is not None
        assert opened.colleague.ordered_by == ("gitlab:a-person",)

    def test_an_order_typed_for_someone_else_never_names_them(self) -> None:
        OnBehalfApproval.record(self.target, "post_comment", "gitlab:another-person")
        OnBehalfApproval.record(self.target, "post_comment", "gitlab:nobody-registered")

        with verified_identity("slack:U-PERSON"):
            assert self._note() == ()
        assert self._note() == ()

    def test_the_factory_owner_s_order_counts_only_while_the_owner_is_the_verified_person(self) -> None:
        Operator.objects.filter(holds_merge_pool=True).update(holds_merge_pool=False)
        Operator.objects.create(gitlab_handle="another-person", role=OperatorRole.ADMIN, holds_merge_pool=True)
        OnBehalfApproval.record(self.target, "post_comment", "gitlab:another-person")

        assert self._note() == ()
        with verified_identity("slack:U-PERSON"):
            assert self._note() == ()
        with verified_identity("gitlab:another-person"):
            assert self._note() == ("gitlab:another-person",)

    def test_a_spent_order_is_not_signed(self) -> None:
        OnBehalfApproval.record(self.target, "post_comment", "gitlab:a-person")
        OnBehalfApproval.consume(self.target, "post_comment")

        with verified_identity("gitlab:a-person"):
            assert self._note() == ()

    def test_the_receipt_names_its_act_and_the_note_s_text(self) -> None:
        receipt = _signed(FACTORY, Verb.NOTE, note="A finding.")

        with pytest.raises(ReceiptRefusedError, match="the receipt is for note, not approve"):
            _opened(self.public, receipt, FACTORY)
        with pytest.raises(ReceiptRefusedError, match="another text than the note asked"):
            _opened(self.public, receipt, FACTORY, Verb.NOTE, "Another finding.")

    def test_an_approval_s_note_and_a_merge_s_messages_are_the_text_their_receipt_is_for(self) -> None:
        approval = _signed(FACTORY, note="Reviewed at c0ffee12.")
        merge = signed(OwnerRequest(Verb.MERGE, FACTORY, IID, HEAD, OWNER, merge=MergeOptions("feat: x", "feat: x")))
        check = ReceiptCheck(self.public, time.time())

        assert _opened(self.public, approval, FACTORY, note="Reviewed at c0ffee12.") is not None
        with pytest.raises(ReceiptRefusedError, match="another text than the approve asked"):
            _opened(self.public, approval, FACTORY)
        assert check.opened(merge) is not None
        for changed in (
            MergeOptions("feat: y", "feat: x"),
            MergeOptions("feat: x", "feat: y"),
            MergeOptions("feat: x", "feat: x", squash=False),
        ):
            with pytest.raises(ReceiptRefusedError, match="another text than the merge asked"):
                check.opened(replace(merge, merge=changed))


class _UnreadableDetail(FakeMergeRequest):
    def detail(self) -> RawAPIDict:
        raise httpx.ConnectError(self.url)


def _no_token(url: str) -> FakeMergeRequest:
    raise MergeRequestUnreadableError(url, "token")


class TestAMergeRequestThatCannotBeReadIsNotSigned(TestCase):
    def setUp(self) -> None:
        self.enterContext(receipt_keys())

    def test_no_receipt_is_signed_and_the_reason_names_the_unreadable_merge_request(self) -> None:
        unreadable = {"no token for its forge": _no_token, "the detail read fails": _UnreadableDetail}
        for case, served in unreadable.items():
            with (
                self.subTest(case=case),
                patch.object(GitLabMergeRequest, "for_url", served),
                pytest.raises(ReceiptSealError, match=rf"of {re.escape(PRODUCT_URL)}, so no receipt was signed"),
            ):
                _signed(PRODUCT)
