import json
import os
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.approvals.approval_outcome import ApprovalOutcome
from teatree.approvals.colleague_consent import FACTORY_STANDING_DESIGN, STANDING_DESIGN
from teatree.approvals.operator_identity import OperatorIdentity
from teatree.approvals.owner_reviewer import (
    OwnerReviewerScanner,
    approve_as_consented,
    approve_on_record,
    approve_spending_order,
)
from teatree.approvals.self_maintained import SELF_MAINTAINED_REPOS
from teatree.core.models import (
    ConfigSetting,
    DeferredQuestion,
    Mode,
    ModeOverride,
    OnBehalfApproval,
    OwnerGrant,
    OwnerGrantUse,
    PullRequest,
    ReviewVerdict,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.owner_grant import GrantScope, GrantWitness
from teatree.core.models.review_target import ReviewTarget
from teatree.core.publishing.forge_head import ForgeHead
from teatree.core.review.mr_outcome import MR_OUTCOME_KEY, ApprovalState, attempt_summary
from teatree.core.review.review_flow import ReviewFacts
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.hooks.gate_escape import COLLEAGUE_APPROVE_GATE
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import declaring, entry
from tests._fake_gitlab_forge import BOT, FACTORY_IID, FACTORY_MR_URL, FACTORY_SLUG
from tests._fake_gitlab_merge_request import AFTER_PUSH, HEAD, FakeMergeRequest, approval
from tests._forge_writer_kit import Seen
from tests._overlay_hooks import stub_overlay
from tests._owner_verb_kit import (
    COLLEAGUE,
    OWNER,
    POOL_TOKEN,
    PRODUCT,
    CountingForge,
    cold_review,
    issued_clear,
    owner_pool,
    pool_secret,
    receipt_keys,
    writer_with_owner_pool,
)
from tests._source_activity_kit import factory_logins_declared

if TYPE_CHECKING:
    from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest

_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/7400"
_PRODUCT_IID = 593
_SERVICE = "example-group/svc-stock"
_SERVICE_IID = 355


def _reviewed(url: str = _MR) -> Ticket:
    ticket = Ticket.objects.create(issue_url=url, overlay="t3-teatree", role=Ticket.Role.REVIEWER)
    session = Session.objects.create(ticket=ticket, agent_id="reviewer")
    Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)
    return ticket


class TestAColleagueMergeRequestIsApprovedThenHandedToTheOwner(TestCase):
    def setUp(self) -> None:
        _reviewed()
        self.merge_request = FakeMergeRequest(_MR)
        self.author_is_owner: bool | None = False
        self.checks = "green"
        self.reviewed = ReviewFacts(ours=True, reviewed_at_head=True)
        self.approve = MagicMock(return_value="")
        self.host = MagicMock(forge="gitlab")
        self.host.assign_reviewer.return_value = True
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda _url: self.merge_request),
            ("is_self_authored", lambda *_: self.author_is_owner),
            ("_approve_as_owner", self.approve),
            ("check_on_behalf", lambda *_, **__: ""),
        ]:
            self.enterContext(patch(f"teatree.approvals.owner_reviewer.{target}", value))

        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.review_facts",
                side_effect=lambda *_, checks_green, **__: replace(self.reviewed, checks_green=checks_green),
            )
        )
        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.read_forge_head",
                side_effect=lambda *_, **__: ForgeHead(self.merge_request.head, approved_at_head=False),
            )
        )
        self.enterContext(
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status",
                side_effect=lambda **_: self.checks,
            )
        )

    def _scan(self) -> list[str]:
        scanner = OwnerReviewerScanner(hosts=(self.host,), owner_identities=("the-owner",), overlay_name="t3-teatree")
        return [signal.kind for signal in scanner.scan()]

    def test_a_clean_review_approves_and_adds_only_the_owner_as_reviewer(self) -> None:
        assert self._scan() == ["factory_followup.approved", "factory_followup.owner_added"]
        self.approve.assert_called_once_with(
            self.merge_request, PrRef("example-group/example-client", 7400, "gitlab"), HEAD, owner="the-owner"
        )
        self.host.assign_reviewer.assert_called_once_with(pr_url=_MR, username="the-owner")
        assert not DeferredQuestion.objects.exists()

    def test_an_owner_already_approving_and_reviewing_needs_nothing(self) -> None:
        self.merge_request = FakeMergeRequest(
            _MR, approvers=[approval("the-owner", AFTER_PUSH)], reviewers=["the-owner"]
        )

        assert self._scan() == []
        self.approve.assert_not_called()
        self.host.assign_reviewer.assert_not_called()

    def test_a_review_already_approved_by_the_factory_gets_no_second_approval(self) -> None:
        self.reviewed = replace(self.reviewed, approved_at_head=True, approved_by_us=True)

        assert self._scan() == ["factory_followup.owner_added"]
        self.approve.assert_not_called()

    def test_nothing_happens_without_a_clean_verdict_or_on_an_own_merge_request(self) -> None:
        clean = self.reviewed
        for case, (author_is_owner, reviewed) in {
            "no review at the head": (False, ReviewFacts(ours=True)),
            "a blocker posted": (False, replace(clean, blockers=1, blockers_carried=1)),
            "a blocker not posted yet": (False, replace(clean, blockers=1)),
            "owner-authored": (True, clean),
            "authorship unreadable": (None, clean),
        }.items():
            with self.subTest(case=case):
                self.author_is_owner = author_is_owner
                self.reviewed = reviewed

                assert self._scan() == []

        self.approve.assert_not_called()
        self.host.assign_reviewer.assert_not_called()

    def test_nothing_is_approved_unless_the_merge_request_is_ready_at_its_live_head(self) -> None:
        for case, (checks, draft) in {
            "pending checks": ("pending", False),
            "red checks": ("failed", False),
            "draft": ("green", True),
        }.items():
            with self.subTest(case=case):
                self.checks = checks
                self.merge_request = FakeMergeRequest(_MR, draft=draft)

                assert self._scan() == []

        self.approve.assert_not_called()
        self.host.assign_reviewer.assert_not_called()

    def test_a_refused_approval_does_not_hand_the_merge_request_to_the_owner(self) -> None:
        self.approve.return_value = "refused: review before approve"

        assert self._scan() == ["factory_followup.approve_refused"]
        self.host.assign_reviewer.assert_not_called()

    def test_a_renovate_merge_request_with_a_clean_review_is_never_approved(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])
        self.merge_request = FakeMergeRequest(
            _MR, author="group_1_bot_abc", bot=True, source_branch="renovate/base-images"
        )

        assert self._scan() == []
        self.approve.assert_not_called()
        self.host.assign_reviewer.assert_not_called()


class TestAnAdminsOrderApprovesAsHimThroughTheWriter(TestAColleagueMergeRequestIsApprovedThenHandedToTheOwner):
    _TARGET = "example-group/example-client!7400"

    def setUp(self) -> None:
        super().setUp()
        for target, value in [
            ("resolve_base_url", lambda _repo: "https://gitlab.com/api/v4"),
            ("get_backend_provider", lambda: SimpleNamespace(get_code_host_for_url=lambda *_: self.host)),
            ("get_overlay", lambda _name: None),
            ("get_effective_settings", lambda _overlay: SimpleNamespace(user_identity_aliases=["the-owner"])),
        ]:
            self.enterContext(patch(f"teatree.approvals.owner_reviewer.{target}", value))

    def _approve(self) -> tuple[str, int]:
        return approve_as_consented("example-group/example-client", 7400)

    def test_his_recorded_order_approves_as_him_and_no_one_else(self) -> None:
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the.admin", source="slack:D1:1.000001")

        message, code = self._approve()

        assert (message, code) == (f"OK approved {self._TARGET} as the.admin", 0)
        self.approve.assert_called_once_with(
            self.merge_request, PrRef("example-group/example-client", 7400, "gitlab"), HEAD, owner="the.admin"
        )

    def test_a_typed_consent_acts_as_the_owner_and_never_as_another_admin(self) -> None:
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the.admin")

        refused, refused_code = self._approve()
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the-owner")
        approved = self._approve()

        assert refused_code == 1
        assert "no admin order covers it" in refused
        assert approved == (f"OK approved {self._TARGET} as the-owner", 0)

    def test_without_an_order_nothing_is_approved_and_the_refusal_names_the_order_that_would(self) -> None:
        message, code = self._approve()

        assert code == 1
        assert "Slack message ordering the approval" in message
        self.approve.assert_not_called()

    def test_without_a_clean_review_at_the_head_it_names_the_review_to_start(self) -> None:
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the.admin", source="slack:D1:1.000001")
        self.reviewed = ReviewFacts(ours=True)

        message, code = self._approve()

        assert code == 1
        assert "no clean review is recorded at its head" in message
        assert "start its review ticket" in message
        self.approve.assert_not_called()

    def test_a_merge_request_that_is_not_open_is_named_so_and_no_review_is_asked_for(self) -> None:
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the.admin", source="slack:D1:1.000001")
        self.merge_request = FakeMergeRequest(_MR, state="merged")

        message, code = self._approve()

        assert (message, code) == (f"Not approved {self._TARGET}: the merge request is not open", 1)
        self.approve.assert_not_called()

    def test_an_approval_that_already_stands_asks_for_no_review(self) -> None:
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the.admin", source="slack:D1:1.000001")
        self.merge_request = FakeMergeRequest(_MR, approvers=[approval("the.admin", AFTER_PUSH)])

        message, code = self._approve()

        assert (message, code) == (f"Not approved {self._TARGET}: the.admin's approval already stands", 1)
        self.approve.assert_not_called()

    def test_a_merge_request_that_names_no_head_is_refused_saying_so(self) -> None:
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the.admin", source="slack:D1:1.000001")
        self.merge_request = FakeMergeRequest(_MR, head="")

        message, code = self._approve()

        assert (message, code) == (f"Not approved {self._TARGET}: the merge request names no head", 1)
        self.approve.assert_not_called()

    def test_an_order_lets_the_recorded_review_approve_while_the_posture_holds_colleague_reviews(self) -> None:
        ticket = Ticket.objects.get(issue_url=_MR)
        for target, value in [
            ("colleague_action_allowed", lambda _action: False),
            ("loop_admits", lambda _domain: True),
            ("get_effective_settings", lambda _overlay: SimpleNamespace(user_identity_aliases=["the-owner"])),
            ("get_overlay_for_ticket", lambda _ticket: None),
        ]:
            self.enterContext(patch(f"teatree.approvals.owner_reviewer.{target}", value))

        held = approve_on_record(ticket, _MR, HEAD)
        OnBehalfApproval.record(self._TARGET, "approve", "gitlab:the-owner", source="slack:D1:1.000001")
        ordered = approve_on_record(ticket, _MR, HEAD)

        assert (held.state, bool(held.reason)) == (ApprovalState.NOT_ATTEMPTED, True)
        assert "factory_followup.approved" in [signal.kind for signal in ordered.signals]


class TestAPersonsFactoryMergeRequestIsReviewedLikeAProductOneInAfk(TestCase):
    def setUp(self) -> None:
        Mode.objects.update_or_create(name="afk", defaults={"entries": {}, "allowed_actions": []})
        ModeOverride.objects.set_override("afk", reason="the posture this test exercises")
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {SELF_MAINTAINED_REPOS: [FACTORY_SLUG]}})
        ticket = _reviewed(FACTORY_MR_URL)
        cold_review(FACTORY_IID, project=FACTORY_SLUG, ticket=ticket)
        issued_clear(FACTORY_IID, project=FACTORY_SLUG)
        self.enterContext(patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=OWNER))
        self.enterContext(receipt_keys())
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))
        self.author_is_owner = False
        self.worker_view = FakeMergeRequest(FACTORY_MR_URL, author=COLLEAGUE)
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda _url: self.worker_view),
            ("is_self_authored", lambda *_: self.author_is_owner),
        ]:
            self.enterContext(patch(f"teatree.approvals.owner_reviewer.{target}", value))
        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.read_forge_head",
                return_value=ForgeHead(self.worker_view.head, approved_at_head=False),
            )
        )
        self.enterContext(
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green")
        )

    def _scan(self, forge: CountingForge) -> tuple[list[str], list[object]]:
        scanner = OwnerReviewerScanner(
            hosts=(MagicMock(forge="gitlab"),), owner_identities=(OWNER,), overlay_name="t3-teatree"
        )
        with writer_with_owner_pool(forge) as (socket, seen), patch.dict(os.environ, {SOCKET_SETTING: socket}):
            kinds = [signal.kind for signal in scanner.scan()]
        return kinds, list(seen.recorded)

    def test_a_colleagues_factory_merge_request_is_approved_as_the_owner_under_the_standing_design(self) -> None:
        forge = CountingForge(author=COLLEAGUE)

        kinds, recorded = self._scan(forge)

        assert kinds[0] == "factory_followup.approved"
        assert forge.landed == [("POST", "approve")]
        [row] = recorded
        assert json.loads(row.written_as)["receipts"]["consent"] == FACTORY_STANDING_DESIGN

    def test_the_owners_own_factory_merge_request_gets_no_approval_attempt(self) -> None:
        self.author_is_owner = True
        self.worker_view = FakeMergeRequest(FACTORY_MR_URL, author=OWNER)
        forge = CountingForge(author=OWNER)

        kinds, recorded = self._scan(forge)

        assert kinds == []
        assert forge.writes == []
        assert recorded == []


class TestTheOwnersApprovalGoesThroughTheWriter(TestCase):
    """The scanner holds no person credential: the approval is the writer's, under the owner pool, at the live head."""

    def setUp(self) -> None:
        url = f"https://gitlab.com/{PRODUCT}/-/merge_requests/{_PRODUCT_IID}"
        ticket = _reviewed(url)
        cold_review(_PRODUCT_IID, project=PRODUCT, ticket=ticket)
        OnBehalfApproval.record(f"{PRODUCT}!{_PRODUCT_IID}", "approve", f"gitlab:{OWNER}")
        self.enterContext(patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=OWNER))
        self.enterContext(receipt_keys())
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))
        worker_view = FakeMergeRequest(url, author=COLLEAGUE)
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda _url: worker_view),
            ("is_self_authored", lambda *_: False),
        ]:
            self.enterContext(patch(f"teatree.approvals.owner_reviewer.{target}", value))
        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.read_forge_head",
                return_value=ForgeHead(worker_view.head, approved_at_head=False),
            )
        )
        self.enterContext(
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green")
        )
        self.enterContext(
            patch(
                "teatree.cli.review.operator_target.resolve_operator",
                side_effect=AssertionError("the scanner never resolves a person token itself"),
            )
        )

    def test_a_colleagues_product_merge_request_is_approved_by_the_writer_under_the_owner_pool(self) -> None:
        forge = CountingForge(author=COLLEAGUE)
        scanner = OwnerReviewerScanner(
            hosts=(MagicMock(forge="gitlab"),), owner_identities=(OWNER,), overlay_name="t3-teatree"
        )
        with (
            writer_with_owner_pool(forge, owner_pool()) as (socket, seen),
            patch.dict(os.environ, {SOCKET_SETTING: socket}),
        ):
            signals = scanner.scan()

        assert signals[0].kind == "factory_followup.approved", signals[0].summary
        assert ("POST", "approve") in forge.landed
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
        assert [(row.kind, row.status, row.project) for row in seen.recorded] == [("approve", "landed", PRODUCT)]


class TestTheDelegatedApprovalSpendsOneOrder(TestTheOwnersApprovalGoesThroughTheWriter):
    def test_a_delegated_approval_uses_only_the_order_selected_for_the_write(self) -> None:
        target = f"{PRODUCT}!{_PRODUCT_IID}"
        first = OnBehalfApproval.objects.for_action(target, "approve").get()
        later = OnBehalfApproval.record(target, "approve", f"gitlab:{OWNER}")
        url = f"https://gitlab.com/{PRODUCT}/-/merge_requests/{_PRODUCT_IID}"
        forge = CountingForge(author=COLLEAGUE)

        with (
            writer_with_owner_pool(forge, owner_pool()) as (socket, seen),
            patch.dict(os.environ, {SOCKET_SETTING: socket}),
        ):
            approval = approve_spending_order(url, host=MagicMock(), owner=OWNER)

        assert approval.landed, approval
        [write] = seen.recorded
        assert json.loads(write.written_as)["receipts"]["consent"] == f"one-shot consent {first.pk}"
        first.refresh_from_db()
        later.refresh_from_db()
        assert first.consumed_at is not None
        assert later.consumed_at is None


class TestTheOwnersApprovalNamesItsConsent(TestCase):
    """The writer approves a colleague's product merge request as the owner; the ledger row names the consent used."""

    def setUp(self) -> None:
        cold_review(_PRODUCT_IID, project=PRODUCT)
        self.enterContext(patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=OWNER))
        self.enterContext(receipt_keys())
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))
        self.url = f"https://gitlab.com/{PRODUCT}/-/merge_requests/{_PRODUCT_IID}"

    def _approve(self, forge: CountingForge) -> tuple[str, list[object]]:
        worker_view = cast("GitLabMergeRequest", FakeMergeRequest(self.url, author=COLLEAGUE))
        with (
            writer_with_owner_pool(forge, owner_pool()) as (socket, seen),
            patch.dict(os.environ, {SOCKET_SETTING: socket}),
        ):
            identity = OperatorIdentity.resolve(worker_view, author=COLLEAGUE, owner=OWNER)
            refusal = identity.approve_colleague(PrRef(PRODUCT, _PRODUCT_IID, "gitlab"), HEAD)
        return refusal, list(seen.recorded)

    def test_with_no_recorded_grant_or_one_shot_the_owner_approves_under_the_standing_design(self) -> None:
        forge = CountingForge(author=COLLEAGUE)

        refusal, recorded = self._approve(forge)

        assert refusal == ""
        assert ("POST", "approve") in forge.landed
        [row] = recorded
        assert json.loads(row.written_as)["receipts"]["consent"] == STANDING_DESIGN
        assert json.loads(row.written_as)["account"] == OWNER

    def test_the_owners_standing_grant_approves_and_the_ledger_row_names_it(self) -> None:
        grant = OwnerGrant.objects.record(
            quote="Yes approve as me",
            source="slack:D0OWNER/1794200000.000100",
            recorded_by="coordinator",
            scope=GrantScope(gates=(COLLEAGUE_APPROVE_GATE,)),
            witness=GrantWitness(quote_found=True),
        )
        forge = CountingForge(author=COLLEAGUE)

        refusal, recorded = self._approve(forge)

        assert refusal == ""
        assert ("POST", "approve") in forge.landed
        [row] = recorded
        assert json.loads(row.written_as)["receipts"]["consent"] == f"owner grant {grant.pk}"
        assert OwnerGrantUse.objects.filter(grant=grant, gate=COLLEAGUE_APPROVE_GATE).count() == 1

    def test_a_one_shot_consent_is_spent_once_and_the_next_approval_names_the_standing_design(self) -> None:
        consent = OnBehalfApproval.record(f"{PRODUCT}!{_PRODUCT_IID}", "approve", f"gitlab:{OWNER}")
        first = CountingForge(author=COLLEAGUE)

        refusal, recorded = self._approve(first)

        assert refusal == ""
        assert json.loads(recorded[0].written_as)["receipts"]["consent"] == f"one-shot consent {consent.pk}"
        consent.refresh_from_db()
        assert consent.consumed_at is not None
        again, recorded_again = self._approve(CountingForge(author=COLLEAGUE))
        assert again == ""
        assert json.loads(recorded_again[0].written_as)["receipts"]["consent"] == STANDING_DESIGN

    def test_a_one_shot_consent_from_someone_else_is_left_unspent(self) -> None:
        other = OnBehalfApproval.record(f"{PRODUCT}!{_PRODUCT_IID}", "approve", "gitlab:a-colleague")

        refusal, recorded = self._approve(CountingForge(author=COLLEAGUE))

        assert refusal == ""
        assert json.loads(recorded[0].written_as)["receipts"]["consent"] == STANDING_DESIGN
        other.refresh_from_db()
        assert other.consumed_at is None

    def test_a_refused_post_leaves_the_one_shot_consent_unspent(self) -> None:
        consent = OnBehalfApproval.record(f"{PRODUCT}!{_PRODUCT_IID}", "approve", f"gitlab:{OWNER}")

        refusal, _ = self._approve(CountingForge(author=COLLEAGUE, pipeline_status="failed"))

        assert "CI at" in refusal
        consent.refresh_from_db()
        assert consent.consumed_at is None


class TestTheScannerUsesTheOwnersStandingGrant(TestTheOwnersApprovalGoesThroughTheWriter):
    """With their standing grant recorded and no one-shot consent, the scanner still approves through the writer."""

    def setUp(self) -> None:
        super().setUp()
        OnBehalfApproval.objects.all().delete()
        OwnerGrant.objects.record(
            quote="Yes approve as me",
            source="slack:D0OWNER/1794200000.000100",
            recorded_by="coordinator",
            scope=GrantScope(gates=(COLLEAGUE_APPROVE_GATE,)),
            witness=GrantWitness(quote_found=True),
        )


class TestAColleaguesMergeRequestInAnyOverlayRepositoryIsApprovedAsTheOwner(TestCase):
    """A colleague merge request the factory reviewed clean is approved as the owner in any repository its row lets."""

    def setUp(self) -> None:
        self.enterContext(declaring([entry("svc-stock", _SERVICE)]))
        self.url = f"https://gitlab.com/{_SERVICE}/-/merge_requests/{_SERVICE_IID}"
        ticket = _reviewed(self.url)
        cold_review(_SERVICE_IID, project=_SERVICE, ticket=ticket)
        self.enterContext(patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=OWNER))
        self.enterContext(receipt_keys())
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))
        worker_view = FakeMergeRequest(self.url, author=COLLEAGUE)
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda _url: worker_view),
            ("is_self_authored", lambda *_: False),
        ]:
            self.enterContext(patch(f"teatree.approvals.owner_reviewer.{target}", value))
        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.read_forge_head",
                return_value=ForgeHead(worker_view.head, approved_at_head=False),
            )
        )
        self.enterContext(
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green")
        )

    def _scan(self, forge: CountingForge) -> tuple[list[str], list[object]]:
        scanner = OwnerReviewerScanner(
            hosts=(MagicMock(forge="gitlab"),), owner_identities=(OWNER,), overlay_name="t3-teatree"
        )
        every_project = owner_pool(pool_secret(projects=["*"]))
        with (
            writer_with_owner_pool(forge, every_project) as (socket, seen),
            patch.dict(os.environ, {SOCKET_SETTING: socket}),
        ):
            signals = scanner.scan()
        return [f"{signal.kind}: {signal.summary}" for signal in signals], list(seen.recorded)

    def test_with_no_grant_or_consent_recorded_it_is_approved_under_the_standing_design(self) -> None:
        forge = CountingForge(author=COLLEAGUE)

        signals, recorded = self._scan(forge)

        assert signals[0].startswith("factory_followup.approved"), signals
        assert ("POST", "approve") in forge.landed
        [row] = recorded
        assert (row.kind, row.status, row.project) == ("approve", "landed", _SERVICE)
        assert json.loads(row.written_as)["receipts"]["consent"] == STANDING_DESIGN

    def test_a_merge_request_the_factory_delivers_there_is_not_approved_as_a_colleagues(self) -> None:
        delivering = Ticket.objects.create(issue_url=f"https://gitlab.com/{_SERVICE}/-/issues/1", overlay="t3-teatree")
        PullRequest.objects.create(
            ticket=delivering, overlay="t3-teatree", url=self.url, repo=_SERVICE, iid=str(_SERVICE_IID)
        )
        forge = CountingForge(author=COLLEAGUE)

        signals, _recorded = self._scan(forge)

        assert signals[0].startswith("factory_followup.approve_refused"), signals
        assert ("POST", "approve") not in forge.landed


class TestTheScannerApprovesAColleaguesProductMergeRequestUnderEveryPosture(TestTheOwnersApprovalGoesThroughTheWriter):
    """Away posture on, no grant and no one-shot consent: the writer still approves as the owner at the live head."""

    def setUp(self) -> None:
        super().setUp()
        OnBehalfApproval.objects.all().delete()
        Mode.objects.update_or_create(name="afk", defaults={"entries": {}, "allowed_actions": []})
        ModeOverride.objects.set_override("afk", reason="the posture this test exercises")


_NIT = {"severity": "minor", "kind": "nit", "summary": "name the argument", "file": "a.py", "line": 3}
_BLOCKER = {"severity": "high", "kind": "blocking", "summary": "the rows are lost on retry", "file": "a.py", "line": 9}
_MOVED_HEAD = "d00dfeed1234567890d00dfeed1234567890d00d"


class _LiveHeadMergeRequest(FakeMergeRequest):
    def __init__(self, url: str, *, head: str, state: str = "opened", approvers: list[dict[str, object]]) -> None:
        super().__init__(url)
        self.live_head = head
        self.state = state
        self.approvers = approvers

    def detail(self) -> dict[str, object]:
        return {**super().detail(), "sha": self.live_head, "state": self.state}


class _RecordedColleagueReview(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(
            issue_url=_MR, overlay="t3-teatree", role=Ticket.Role.REVIEWER, extra={"reviewed_sha": HEAD}
        )
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="reviewing"
        )
        self.task.claim(claimed_by="review-agent")
        self.steps: list[str] = []
        self.followup_loop_on = True
        self.live_head = HEAD
        self.mr_state = "opened"
        self.checks = "green"
        self.approvers: list[dict[str, object]] = []
        host = MagicMock()
        host.assign_reviewer.return_value = True
        for target, value in [
            (
                "GitLabMergeRequest.for_url",
                lambda _url: _LiveHeadMergeRequest(
                    _MR, head=self.live_head, state=self.mr_state, approvers=self.approvers
                ),
            ),
            ("is_self_authored", lambda *_: False),
            ("loop_admits", lambda name: name == "followup" and self.followup_loop_on),
            ("get_effective_settings", lambda _overlay: SimpleNamespace(user_identity_aliases=["the-owner"])),
            ("get_backend_provider", lambda: SimpleNamespace(get_code_host_for_url=lambda *_: host)),
        ]:
            self.enterContext(patch(f"teatree.approvals.owner_reviewer.{target}", value))
        self.enterContext(
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", side_effect=lambda **_: self.checks
            )
        )
        self.enterContext(
            patch(
                "teatree.core.review.review_flow_state.read_forge_head",
                lambda *_args, **_kwargs: ForgeHead(head_sha=self.live_head, approved_at_head=False),
            )
        )

    def _said(self) -> dict[str, tuple[str, str]]:
        return {part: (said["state"], said["reason"]) for part, said in self.result[MR_OUTCOME_KEY].items()}

    def _record(
        self,
        findings: list[dict[str, object]],
        verdict: str = "merge_safe",
        gaps: tuple[str, ...] = (),
        *,
        head: str = HEAD,
    ) -> str:
        envelope = {
            "verdict": verdict,
            "reviewed_sha": head,
            "reviewer_identity": "cold-reviewer-agent",
            "gh_verify_result": "pending" if gaps else "green",
            "blast_class": "logic",
            "findings": findings,
            **({"evidence_gaps": list(gaps)} if gaps else {}),
        }
        self.result = {"summary": "Cold review.", "review_verdict": envelope}
        with patch("teatree.core.review.nit_publish.publish_nits", side_effect=lambda *_: self.steps.append("nits")):
            return record_returned_review_envelope(self.task, self.result, phase="reviewing")


class TestARecordedReviewIsApprovedInTheSameOperationAsItsComments(_RecordedColleagueReview):
    """The recording posts the review's comments, then approves at the reviewed head; the scanner only retries."""

    def setUp(self) -> None:
        super().setUp()
        self.approve = MagicMock(side_effect=self._approved)
        self.enterContext(patch("teatree.approvals.owner_reviewer._approve_as_owner", self.approve))

    def _approved(self, *_args: object, **_kwargs: object) -> str:
        self.steps.append("approve")
        return ""

    def test_the_result_records_what_the_server_did_on_the_merge_request(self) -> None:
        assert self._record([_NIT]) == ""

        assert self._said() == {
            "findings": ("none", "the verdict holds no blocking finding"),
            "nits": ("posted", ""),
            "approval": ("landed", f"approved at {HEAD[:8]} after a clean review"),
        }
        assert re.match(r"as recorded \d{4}-\d\d-\d\d \d\d:\d\d UTC: findings none", attempt_summary(self.result))

    def test_an_approval_that_raised_is_recorded_as_failed_and_the_recording_stands(self) -> None:
        self.approve.side_effect = RuntimeError("the writer went away")

        assert self._record([_NIT]) == ""

        assert self._said()["approval"] == (
            "failed",
            "RuntimeError: the writer went away; the follow-up loop retries it",
        )

    def test_a_merge_request_merged_before_the_approval_is_recorded_as_not_approved_with_why(self) -> None:
        self.mr_state = "merged"

        assert self._record([_NIT]) == ""

        self.approve.assert_not_called()
        assert self._said()["approval"] == ("not_attempted", "the merge request is not open")

    def test_a_nits_only_review_is_approved_right_after_its_comments(self) -> None:
        assert self._record([_NIT]) == ""

        assert self.steps == ["nits", "approve"]
        assert self.approve.call_args.args[2] == HEAD

    def test_a_review_that_could_not_read_the_pipeline_is_approved_once_the_server_reads_it_green(self) -> None:
        self._record([_NIT], verdict="unverified", gaps=("ci_unreadable",))

        assert self.steps[-1] == "approve"

    def test_a_running_pipeline_approves_nothing_yet(self) -> None:
        self.checks = "pending"

        self._record([_NIT], verdict="unverified", gaps=("ci_unreadable",))

        self.approve.assert_not_called()

    def test_a_running_pipeline_is_approved_by_the_scanner_once_it_turns_green(self) -> None:
        self.checks = "pending"
        self._record([_NIT], verdict="unverified", gaps=("ci_unreadable",))
        self.approve.assert_not_called()
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)

        self.checks = "green"
        OwnerReviewerScanner(
            hosts=(MagicMock(forge="gitlab"),), owner_identities=("the-owner",), overlay_name="t3-teatree"
        ).scan()

        self.approve.assert_called_once()

    def test_a_failed_pipeline_approves_nothing(self) -> None:
        self.checks = "failed"

        self._record([_NIT], verdict="unverified", gaps=("ci_unreadable",))

        self.approve.assert_not_called()

    def test_a_review_missing_other_evidence_is_not_approved_on_a_green_pipeline(self) -> None:
        self._record([_NIT], verdict="unverified", gaps=("ci_unreadable", "tests_unavailable"))

        self.approve.assert_not_called()

    def test_a_blocker_is_never_approved(self) -> None:
        self._record([_BLOCKER], verdict="hold")

        self.approve.assert_not_called()

    def test_red_ci_is_never_approved(self) -> None:
        self.checks = "failed"

        assert self._record([_NIT]) == ""

        self.approve.assert_not_called()

    def test_a_head_moved_since_the_verdict_posts_nothing_and_approves_nothing(self) -> None:
        self.live_head = _MOVED_HEAD
        forge = MagicMock()
        forge.fetch_live_head_sha.return_value = _MOVED_HEAD
        provider = SimpleNamespace(get_code_host_for_url=lambda *_: forge)
        envelope = {
            "verdict": "merge_safe",
            "reviewed_sha": HEAD,
            "reviewer_identity": "cold-reviewer-agent",
            "gh_verify_result": "green",
            "blast_class": "logic",
            "findings": [_NIT],
        }

        with patch("teatree.core.review.nit_publish.get_backend_provider", lambda: provider):
            record_returned_review_envelope(
                self.task, {"summary": "Cold review.", "review_verdict": envelope}, phase="reviewing"
            )

        self.approve.assert_not_called()
        assert [call[0] for call in forge.method_calls if call[0] != "fetch_live_head_sha"] == []

    def test_a_failed_approval_leaves_the_recording_whole_and_the_scanner_finishes_it(self) -> None:
        self.approve.side_effect = RuntimeError("the writer went away")

        assert self._record([_NIT]) == ""
        assert ReviewVerdict.objects.filter(slug="example-group/example-client", pr_id=7400).exists()

        self.approve.side_effect = self._approved
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)
        scanner = OwnerReviewerScanner(
            hosts=(MagicMock(forge="gitlab"),), owner_identities=("the-owner",), overlay_name="t3-teatree"
        )

        assert next(signal.kind for signal in scanner.scan()) == "factory_followup.approved"
        assert self.approve.call_count == 2

    def test_the_hook_asked_is_the_one_of_the_tickets_own_overlay(self) -> None:
        asked: list[Ticket] = []
        hook = MagicMock()
        own = stub_overlay(approve_after_review=hook)
        with patch(
            "teatree.agents.review_publication.get_overlay_for_ticket",
            lambda ticket: asked.append(ticket) or own,
        ):
            assert self._record([_NIT]) == ""

        assert asked == [self.ticket]
        hook.assert_called_once_with(self.ticket, _MR, HEAD)
        self.approve.assert_not_called()

    def _recorded_approval_answering(self, answer: object) -> dict[str, str]:
        own = stub_overlay(approve_after_review=MagicMock(return_value=answer))
        with patch("teatree.agents.review_publication.get_overlay_for_ticket", lambda _ticket: own):
            assert self._record([_NIT]) == ""
        return self.result[MR_OUTCOME_KEY]["approval"]

    def test_a_hook_that_answers_no_mapping_is_recorded_as_a_failed_approval_with_why(self) -> None:
        recorded = self._recorded_approval_answering(None)

        assert recorded["state"] == "failed"
        assert "names no approval outcome" in recorded["reason"]

    def test_a_hook_that_answers_an_unknown_state_is_recorded_as_a_failed_approval_with_why(self) -> None:
        recorded = self._recorded_approval_answering({"state": "approved-maybe", "reason": "it went fine"})

        assert recorded["state"] == "failed"
        assert "names no approval outcome" in recorded["reason"]

    def test_the_approval_names_the_recorded_merge_request_never_the_tickets_issue(self) -> None:
        issue = "https://gitlab.com/example-group/example-client/-/issues/12"
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url=issue)
        self.task.refresh_from_db()
        recorded_on = ReviewTarget(
            slug="example-group/example-client",
            pr_id=7400,
            head_sha=HEAD,
            claim_head_sha=HEAD,
            host_kind="gitlab",
        )
        hook = MagicMock()
        own = stub_overlay(approve_after_review=hook)
        with (
            patch("teatree.agents.review_envelope_recorder.review_target_for_task", lambda _task: recorded_on),
            patch("teatree.agents.review_envelope_preparation.review_target_for_task", lambda _task: recorded_on),
            patch("teatree.agents.review_publication.get_overlay_for_ticket", lambda _ticket: own),
        ):
            assert self._record([_NIT]) == ""

        hook.assert_called_once()
        assert hook.call_args.args[1:] == (_MR, HEAD)

    def test_an_empty_reviewed_head_never_approves_at_recording(self) -> None:
        assert self._record([_NIT]) == ""
        self.approve.reset_mock()

        assert approve_on_record(self.ticket, _MR, "") == ApprovalOutcome.not_attempted("the review names no head")
        self.approve.assert_not_called()

        assert approve_on_record(self.ticket, _MR, HEAD)
        self.approve.assert_called_once()

    def test_a_ticket_of_another_overlay_is_not_approved(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(overlay="t3-another")
        self.task = Task.objects.get(pk=self.task.pk)
        default_overlay = DefaultOverlay()
        with (
            patch("teatree.agents.review_publication.get_overlay_for_ticket", lambda _ticket: default_overlay),
            patch("teatree.approvals.owner_reviewer.get_overlay_for_ticket", lambda _ticket: default_overlay),
        ):
            assert self._record([_NIT]) == ""

        assert self.steps == ["nits"]
        self.approve.assert_not_called()

    def test_a_disabled_followup_loop_does_not_approve(self) -> None:
        self.followup_loop_on = False

        assert self._record([_NIT]) == ""

        assert self.steps == ["nits"]
        self.approve.assert_not_called()

    def test_no_declared_owner_approves_nothing_at_recording(self) -> None:
        with patch(
            "teatree.approvals.owner_reviewer.get_effective_settings",
            lambda _overlay: SimpleNamespace(user_identity_aliases=[]),
        ):
            assert self._record([_NIT]) == ""

        self.approve.assert_not_called()

    def test_a_held_colleague_posture_approves_nothing_at_recording(self) -> None:
        with patch("teatree.approvals.owner_reviewer.colleague_action_allowed", return_value=False):
            assert self._record([_NIT]) == ""

        self.approve.assert_not_called()


class TestAReReviewAtAPushedHeadApprovesAgainInEitherMode(_RecordedColleagueReview):
    """A push resets the approvals, so a clean re-review at the new head approves there again, always as the owner."""

    def setUp(self) -> None:
        super().setUp()
        self.approved_heads: list[str] = []
        self.push_resets_approvals = True
        self.forge = CountingForge(author=COLLEAGUE)

    def _approve_colleague(self, _ref: PrRef, head: str) -> str:
        self.approved_heads.append(head)
        self.approvers.append(approval("the-owner", AFTER_PUSH))
        return ""

    def _review_push_and_review_again(self) -> None:
        assert self._record([_NIT]) == ""
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        self.live_head = self.forge.head = self.forge.pipeline_sha = _MOVED_HEAD
        if self.push_resets_approvals:
            self.approvers.clear()
            self.forge.approvers.clear()
        self.ticket.rearm_review_at(_MOVED_HEAD)
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="reviewing"
        )
        self.task.claim(claimed_by="review-agent")
        assert self._record([_NIT], head=_MOVED_HEAD) == ""

    def _as_a_personal_instance(self) -> None:
        own_login = SimpleNamespace(approve_colleague=self._approve_colleague)
        self.enterContext(patch("teatree.approvals.owner_reviewer.writes_with_its_own_login", return_value=True))
        self.enterContext(patch("teatree.approvals.owner_reviewer.OwnLoginApproval", lambda _mr, _owner: own_login))

    def test_a_personal_instance_approves_the_new_head_with_the_owners_own_login(self) -> None:
        self._as_a_personal_instance()

        self._review_push_and_review_again()

        assert self.approved_heads == [HEAD, _MOVED_HEAD]
        assert self._said()["approval"] == ("landed", f"approved at {_MOVED_HEAD[:8]} after a clean review")

    def _as_a_company_instance(self, *, approving_account: str) -> Seen:
        self.enterContext(patch("teatree.approvals.owner_reviewer.writes_with_its_own_login", return_value=False))
        self.enterContext(
            patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=approving_account)
        )
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))
        socket, seen = self.enterContext(writer_with_owner_pool(self.forge, owner_pool()))
        self.enterContext(patch.dict(os.environ, {SOCKET_SETTING: socket}))
        return seen

    def test_a_company_instance_approves_the_new_head_as_the_owner_through_the_writer(self) -> None:
        seen = self._as_a_company_instance(approving_account=OWNER)

        self._review_push_and_review_again()

        assert self.forge.landed == [("POST", "approve")] * 2
        assert {token for _method, _url, token, _body in self.forge.writes} == {POOL_TOKEN}
        written = seen.ledger.latest(1000)
        assert [(json.loads(row.written_as)["account"], row.kind) for row in written] == [(OWNER, "approve")] * 2

    def test_a_company_instance_never_approves_as_the_bot(self) -> None:
        self._as_a_company_instance(approving_account=BOT)

        self._review_push_and_review_again()

        assert self.forge.writes == []

    def test_an_approval_the_push_left_standing_is_not_written_again(self) -> None:
        self.push_resets_approvals = False
        self._as_a_personal_instance()

        self._review_push_and_review_again()

        assert self.approved_heads == [HEAD]
        assert self._said()["approval"] == ("not_attempted", "the-owner's approval already stands")
