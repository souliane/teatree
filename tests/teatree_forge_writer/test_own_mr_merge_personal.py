# test-path: cross-cutting — drives the owner-merge scanner through the personal actions, the train and the core models.
"""A personal instance merges the owner's approved merge requests as them, through a merge train where there is one."""

import hashlib
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.utils import timezone

from teatree.approvals.owner_merge_scope import owner_merge_scope
from teatree.core.merge.bound_token import delegated_merge_account
from teatree.core.merge.train_scan import text_holder
from teatree.core.models import MergeClear, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.ticket_start_record import refuse_start_forever
from teatree.deployment_mode import MODE_SETTING
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from teatree.utils.pr_ref import PrRef
from tests._admin_merge_kit import list_colleagues
from tests._fake_gitlab_merge_request import AFTER_PUSH, HEAD, FakeMergeRequest, approval
from tests._source_activity_kit import declare_factory_logins
from tests.teatree_forge_writer.test_own_mr_merge import _OWNER_MR, _PRODUCT_MR, _doctor, _ScannerHarness

_INTEGRATIONS_MR = "https://gitlab.com/example-group/integrations/-/merge_requests/322"
_PRODUCT_SLUG = "example-group/example-product"
_PERSONAL = {MODE_SETTING: "personal", PERSONAL_ACTIONS_SETTING: "own_mr_merge"}
_PRODUCT_PREFIXES = (
    "https://gitlab.com/example-group/integrations/",
    "https://gitlab.com/example-group/example-client/",
    "https://gitlab.com/example-group/example-product/",
)


class TestAPersonalInstanceMergesTheOwnersApprovedChangesAsHim(_ScannerHarness):
    """One account is the owner and the factory login there: no writer, no merge pool, no listed colleague."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, _PERSONAL))
        self.enterContext(
            patch("teatree.merge_gates.own_mr_merge.declared_identities_for_url", lambda _url: ("the-owner",))
        )
        self.enterContext(patch("teatree.merge_gates.own_mr_merge.bot_listed_prefixes", lambda: _PRODUCT_PREFIXES))
        self.enterContext(patch("teatree.merge_gates.own_mr_merge.factory_prefixes", tuple))
        declare_factory_logins(self, {"gitlab.com": ["the-owner"]})
        list_colleagues(["the-owner"])
        self.operator.owner = ""
        self.operator.writer_configured = False

    def _own(self, url: str, **fields: object) -> None:
        self._owner_mr(url, author="the-owner", **fields)

    def test_a_change_a_colleague_approved_is_cleared_for_that_colleague_and_merged_with_no_writer(self) -> None:
        self._own(_INTEGRATIONS_MR)

        assert self._scan() == ["factory_followup.merged"]
        [clear] = self.keystone.clears
        assert clear[2:4] == ("322", "example-group/integrations")
        assert dict(zip(clear[4::2], clear[5::2], strict=True))["--reviewer-identity"] == "a-colleague"
        assert self.keystone.default_merges == ["example-group/integrations"]
        assert self.relay.requests == []
        assert self.merge_requests[_INTEGRATIONS_MR].writes == []

    def test_a_change_in_a_merge_train_project_joins_the_train_and_then_rides_it(self) -> None:
        Ticket.objects.create(issue_url=_PRODUCT_MR, role=Ticket.Role.REVIEWER, overlay="t3-teatree")
        self._own(_PRODUCT_MR, merge_trains=True, title="feat: a change")
        self.keystone.joins_train = True
        assert self._scan() == ["factory_followup.train_joined"]

        merge_request = self.merge_requests[_PRODUCT_MR]
        merge_request.train_status = "idle"

        assert self._scan() == ["factory_followup.on_train"]
        assert merge_request.writes == []
        assert len(self.keystone.clears) == 1

    def test_a_head_already_riding_ages_without_a_clear(self) -> None:
        Ticket.objects.create(issue_url=_PRODUCT_MR, role=Ticket.Role.REVIEWER, overlay="t3-teatree")
        self._own(_PRODUCT_MR, merge_trains=True, train_status="idle", title="feat: a change")
        assert not KnownIssue.objects.filter(evidence_url=_PRODUCT_MR).exists()
        assert not MergeClear.objects.filter(slug=_PRODUCT_SLUG).exists()

        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=49)):
            assert self._scan() == ["factory_followup.on_train"]

        assert _PRODUCT_MR in _doctor()
        assert not self.keystone.clears

    def test_changed_text_leaves_the_train_when_approval_is_unreadable(self) -> None:
        review = Ticket.objects.create(issue_url=_PRODUCT_MR, role=Ticket.Role.REVIEWER, overlay="t3-teatree")
        joined = {"head": HEAD, "digest": hashlib.sha256(b"feat: original text").hexdigest(), "car": "601"}
        review.merge_extra(set_keys={"merge_train_scanned_text": {f"{_PRODUCT_SLUG}#71": joined}})
        self._own(_PRODUCT_MR, merge_trains=True, train_status="idle", train_car_id=601, title="feat: changed text")

        with patch.object(FakeMergeRequest, "approvals", return_value={}):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.train_left"
        assert signal.payload["head_sha"] == HEAD
        assert signal.payload["approved_green"] is None
        assert self.merge_requests[_PRODUCT_MR].writes == ["leave_train"]
        assert not self.keystone.clears

    def test_a_head_the_train_dropped_is_reported_and_not_offered_again(self) -> None:
        failed = {"id": 7, "ref": "refs/merge-requests/71/train", "status": "failed"}
        self._own(_PRODUCT_MR, merge_trains=True, listed_pipelines=[{**failed, "created_at": AFTER_PUSH}])

        assert self._scan() == ["factory_followup.train_dropped"]
        assert self.keystone.clears == []

    def test_unapproved_held_and_other_peoples_changes_are_left_alone(self) -> None:
        self._own(_INTEGRATIONS_MR, approvers=[])
        self._own(_OWNER_MR, approvers=[approval("the-owner", AFTER_PUSH)])
        self._own(_PRODUCT_MR)
        refuse_start_forever(Ticket.objects.create(issue_url=_PRODUCT_MR, overlay="t3-teatree"), by="owner")
        self.open_in[_PRODUCT_SLUG] = [{"web_url": _PRODUCT_MR, "labels": []}]

        signals = self._signals()

        assert [signal.kind for signal in signals] == ["factory_followup.waiting"] * 3
        held = next(signal for signal in signals if signal.payload["mr_url"] == _PRODUCT_MR)
        assert held.payload["head_sha"] == HEAD
        assert "start" in str(held.payload["status"])
        assert "owner" in str(held.payload["status"])
        assert not self.keystone.clears
        self.host.list_prs.assert_not_called()


class TestTheTextOfATrainRequestIsHeldByItsReviewTicketWhenNoDeliveryTicketHoldsIt(_ScannerHarness):
    def test_the_review_ticket_holds_it(self) -> None:
        ref = PrRef(_PRODUCT_SLUG, 71, "gitlab")
        assert text_holder(ref) is None

        review = Ticket.objects.create(issue_url=_PRODUCT_MR, role=Ticket.Role.REVIEWER, overlay="t3-teatree")

        assert text_holder(ref) == review


def test_a_personal_instance_merges_with_its_own_login_which_is_the_owners() -> None:
    backend = SimpleNamespace(merge_pr_squash_bound=Mock(return_value=SimpleNamespace(returncode=0)))

    with patch.dict(os.environ, _PERSONAL), owner_merge_scope(_PRODUCT_SLUG):
        assert delegated_merge_account(_PRODUCT_SLUG) == ""
        backend.merge_pr_squash_bound(slug=_PRODUCT_SLUG)

    backend.merge_pr_squash_bound.assert_called_once()
