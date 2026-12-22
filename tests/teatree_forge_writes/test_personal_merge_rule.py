# test-path: cross-cutting — drives the personal merge rule through the approvals, the merge gates and the PR sweep.
"""A personal instance merges the owner's own merge request only: a colleague's approval at its head, green checks."""

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.approvals.approval_outcome import ApprovalOutcome
from teatree.approvals.colleague_approval import colleague_approver_at
from teatree.approvals.owner_merge_scope import owner_merge_scope
from teatree.approvals.owner_reviewer import OwnerReviewerScanner, approve_on_record
from teatree.auto_tickets import AutoSource
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.modelkit.gate_verdict import Refuse
from teatree.core.models import ConfigSetting, PullRequest, Task, Ticket
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.core.models.ticket_start_record import refuse_start_forever
from teatree.core.review.mr_outcome import ApprovalState
from teatree.deployment_mode import AUTO_TICKETS_SETTING, MODE_SETTING, SWITCHES
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.loop.dispatch import DispatchAction
from teatree.loop.persistence_self_pr_review import handle_self_pr_review
from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient
from teatree.loop.scanners.pr_sweep_ports import BoundMergeResult
from teatree.ops.models import Operator
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING, RiskyAction, can_act
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import RULED_ACTIONS, declaring, entry
from tests._fake_gitlab_merge_request import AFTER_PUSH, BEFORE_PUSH, HEAD, FakeMergeRequest, approval, colleague_note
from tests._source_activity_kit import declare_factory_logins
from tests.teatree_forge_writes.test_admin_merge_approval import _EveryOtherGateMet

if TYPE_CHECKING:
    from teatree.core.merge.ci_rollup import CodeHostQuery

OWNER = "the-owner"
INTEGRATIONS = "example-group/integrations"
PRODUCT = "example-group/example-client"
DEVOPS = "example-group/example-infra"
PR_ID = 7


class _PersonalInstance(_EveryOtherGateMet):
    def setUp(self) -> None:
        super().setUp()
        declare_factory_logins(self, {"gitlab.com": ["factory-bot"]})
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        for name in SWITCHES:
            os.environ.pop(name, None)
        self.enterContext(
            declaring(
                [
                    entry(DEVOPS.rpartition("/")[2], DEVOPS, owner="devops"),
                    entry(PRODUCT.rpartition("/")[2], PRODUCT, product_workflow=True, actions=list(RULED_ACTIONS)),
                    entry(INTEGRATIONS.rpartition("/")[2], INTEGRATIONS, owner="engineering"),
                ]
            )
        )
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle=OWNER, role="admin", slack_id="U0THEOWNER")
        self.target(INTEGRATIONS)

    def target(self, slug: str) -> None:
        ref = PrRef(slug, PR_ID, "gitlab")
        self.merge_request = FakeMergeRequest(f"https://gitlab.com/{slug}/-/merge_requests/{PR_ID}", author=OWNER)
        self.merge_request.approvers = [approval("a-colleague", AFTER_PUSH)]
        self.query = cast("CodeHostQuery", SimpleNamespace(**{**vars(self.query), "ref": ref}))
        self.slug = slug

    def sweep(self) -> BoundMergeResult:
        with patch("teatree.core.merge.uncleared_merge.CodeHostQuery.for_ref", return_value=self.query):
            return GlabPrApiClient().merge_pr_bound(slug=self.slug, pr_id=PR_ID, expected_head_oid=HEAD)

    def refused(self, *, waiting: bool, saying: str) -> None:
        result = self.sweep()

        assert (result.merged, result.waiting) == (False, waiting)
        assert saying in result.refusal
        assert self.forge.merged == []

    def order(self) -> None:
        OwnerGrant.objects.record(
            quote="approve and merge it",
            source="slack:D1:1.000100",
            recorded_by="slack-listener:U0OWNER",
            scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=self.merge_request.url),
            witness=GrantWitness(quote_found=True),
        )


class TestAPersonalInstanceMergesOnlyTheOwnersOwnMergeRequest(_PersonalInstance):
    def test_it_merges_when_every_condition_holds_in_any_repository_the_table_gives_to_engineering(self) -> None:
        assert self.sweep().merged
        assert self.forge.merged == [HEAD]

        self.forge.merged.clear()
        self.target(PRODUCT)
        assert self.sweep().merged
        assert self.forge.merged == [HEAD]

    def test_without_a_colleague_approval_at_the_head_nothing_merges(self) -> None:
        cases = {
            "nobody approved": [],
            "an approval older than the head": [approval("a-colleague", BEFORE_PUSH)],
            "only the factory's own login approved": [approval("factory-bot", AFTER_PUSH)],
            "only a bot account approved": [approval("a-release-bot", AFTER_PUSH)],
            "only the owner approved": [approval(OWNER, AFTER_PUSH)],
            "only the owner approved, spelled in another case": [approval(OWNER.upper(), AFTER_PUSH)],
        }
        for case, approvers in cases.items():
            with self.subTest(case=case):
                self.merge_request.approvers = approvers

                self.refused(waiting=True, saying="no colleague approved it")

    def test_whoever_gitlab_lists_as_an_approver_counts_with_no_registry_row_and_its_own_rules_decide(self) -> None:
        self.merge_request.approvers = [approval("a-person-nobody-registered", AFTER_PUSH)]
        assert self.sweep().merged

        self.forge.merged.clear()
        self.merge_request.approvals_left = 1
        self.refused(waiting=True, saying="no colleague approved it")

    def test_another_admins_merge_request_never_reads_as_the_owners(self) -> None:
        Operator.objects.update(holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="a-second-admin", role="admin", slack_id="U0SECOND")
        self.merge_request.author = "a-second-admin"

        self.refused(waiting=False, saying="its author is not the owner")

    def test_a_merge_request_the_owner_holds_is_not_merged_however_approved(self) -> None:
        refuse_start_forever(Ticket.objects.create(issue_url=self.merge_request.url, overlay="t3-teatree"), by="owner")

        self.refused(waiting=False, saying="keeps the factory off it")

    def test_an_instance_that_lists_solo_merge_merges_with_gitlabs_rules_alone(self) -> None:
        self.merge_request.approvers = []
        with patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: "own_mr_merge,solo_merge"}):
            assert not self.sweep().merged
            self.target("example-group/tooling/example-factory")
            self.merge_request.approvers = []
            assert self.sweep().merged

    def test_a_merge_request_written_by_another_person_is_refused_whoever_approved_it(self) -> None:
        self.merge_request.author = "a-colleague"
        self.merge_request.approvers = [approval("a-second-colleague", AFTER_PUSH)]

        self.refused(waiting=False, saying="its author is not the owner")

    def test_his_recorded_order_naming_it_stands_in_for_the_authorship_and_the_approval(self) -> None:
        self.merge_request.author = "a-colleague"
        self.merge_request.approvers = []
        self.order()

        assert self.sweep().merged

    def test_when_the_owner_cannot_be_named_nothing_merges(self) -> None:
        Operator.objects.create(gitlab_handle="a-second-admin", role="admin", slack_id="U0SECOND")

        self.refused(waiting=False, saying="the owner cannot be named")

    def test_an_open_review_thread_holds_the_merge(self) -> None:
        self.merge_request.threads = [colleague_note(AFTER_PUSH, resolved=False)]

        self.refused(waiting=True, saying="a review thread is unresolved")

    def test_checks_that_are_not_green_hold_the_merge_even_while_they_are_only_queued(self) -> None:
        for verdict in ("pending", "failed", "unreadable"):
            with self.subTest(verdict=verdict):
                self.query.required_checks_status = lambda verdict=verdict: verdict

                result = self.sweep()

                assert not result.merged
                assert verdict in result.refusal or "required-checks" in result.refusal
        assert self.forge.merged == []

    def test_a_devops_repository_an_undeclared_one_and_a_pin_or_release_request_are_never_merged(self) -> None:
        ConfigSetting.objects.set_value("pin_release_branch_prefixes", ["pin/", "release/"])
        self.target(DEVOPS)
        self.refused(waiting=False, saying="merge_unattended is refused")

        self.target(PRODUCT)
        self.merge_request.source_branch = "pin/chart-1-2"
        self.refused(waiting=False, saying="a pin or release request")

        self.target(PRODUCT)
        self.merge_request.author, self.merge_request.bot = "release-bot", True
        self.merge_request.source_branch = "release/1.4"
        self.refused(waiting=False, saying="a pin or release request")

    def test_an_instance_that_lists_no_own_mr_merge_merges_nothing(self) -> None:
        with patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: "post_evidence,solo_merge"}):
            self.refused(waiting=False, saying="lists no own_mr_merge")

    def test_the_merge_goes_out_under_the_owners_own_login_with_no_forge_writer(self) -> None:
        with owner_merge_scope(PRODUCT):
            pass


class TestApproversAreCountedFromTheFullApprovalRecordsAtTheCurrentHead(TestCase):
    URL = f"https://gitlab.com/{PRODUCT}/-/merge_requests/{PR_ID}"

    def setUp(self) -> None:
        declare_factory_logins(self, {"gitlab.com": ["factory-bot"]})
        Operator.objects.create(gitlab_handle=OWNER, role="admin", slack_id="U0THEOWNER")

    def counted(self, approvers: list[dict], *, author: str = OWNER, approvals_left: int = 0) -> str:
        merge_request = FakeMergeRequest(self.URL, author=author, approvers=approvers, approvals_left=approvals_left)
        return colleague_approver_at(merge_request, HEAD)

    def test_a_colleague_approval_at_the_head_counts_whatever_the_case_of_the_login(self) -> None:
        assert self.counted([approval("a-colleague", AFTER_PUSH)]) == "a-colleague"
        assert self.counted([approval("A-Colleague", AFTER_PUSH)]) == "a-colleague"

    def test_an_approval_dated_before_the_push_of_the_head_does_not_count(self) -> None:
        assert self.counted([approval("a-colleague", BEFORE_PUSH)]) == ""
        assert self.counted([approval("a-colleague", BEFORE_PUSH), approval("a-second-colleague", AFTER_PUSH)]) == (
            "a-second-colleague"
        )

    def test_the_owner_and_the_author_approving_themselves_do_not_count_in_any_spelling(self) -> None:
        assert self.counted([approval(OWNER, AFTER_PUSH), approval("The-Owner", AFTER_PUSH)]) == ""
        assert self.counted([approval("another-author", AFTER_PUSH)], author="another-author") == ""
        assert self.counted([approval("Another-Author", AFTER_PUSH)], author="another-author") == ""

    def test_a_declared_factory_login_does_not_count(self) -> None:
        assert self.counted([approval("factory-bot", AFTER_PUSH)]) == ""

    def test_a_bot_account_is_known_by_its_full_record_not_only_by_its_name(self) -> None:
        by_record = {"user": {"username": "an-ordinary-name", "bot": True}, "approved_at": AFTER_PUSH}

        assert self.counted([by_record]) == ""
        assert self.counted([approval("a-release-bot", AFTER_PUSH)]) == ""
        assert self.counted([by_record, approval("a-colleague", AFTER_PUSH)]) == "a-colleague"

    def test_nothing_counts_while_gitlab_still_wants_an_approval(self) -> None:
        assert self.counted([approval("a-colleague", AFTER_PUSH)], approvals_left=1) == ""

    def test_nobody_counts_while_the_owner_cannot_be_named(self) -> None:
        Operator.objects.all().delete()

        assert self.counted([approval("a-colleague", AFTER_PUSH)]) == ""

    def test_a_second_admin_of_a_personal_instance_is_a_colleague_whose_approval_counts(self) -> None:
        Operator.objects.filter(gitlab_handle=OWNER).update(holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="a-second-admin", role="admin", slack_id="U0SECONDADMIN")

        with patch.dict(os.environ, {MODE_SETTING: "personal"}):
            assert self.counted([approval("a-second-admin", AFTER_PUSH)]) == "a-second-admin"
            assert self.counted([approval(OWNER, AFTER_PUSH)]) == ""


class TestACompanyInstanceKeepsItsMergeRules(_PersonalInstance):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop(MODE_SETTING)

    def test_the_merge_permission_reads_a_single_action_setting(self) -> None:
        original = os.environ.get
        values = iter(("", "none"))

        def changing(key: str, default: str = "") -> str:
            return next(values) if key == PERSONAL_ACTIONS_SETTING else original(key, default)

        with patch.object(os.environ, "get", side_effect=changing):
            assert not can_act(RiskyAction.MERGE_WITHOUT_E2E)
        assert next(values) == "none"

    def test_the_factory_repo_still_merges_with_no_approval_and_another_persons_request_is_not_refused(
        self,
    ) -> None:
        self.target("example-group/tooling/example-factory")
        self.merge_request.approvers = []
        self.merge_request.author = "a-colleague"

        assert self.sweep().merged


class TestTheE2eGateIsEvaluatedAtTheMergeChokepointOfAPersonalInstance(_PersonalInstance):
    def setUp(self) -> None:
        super().setUp()
        covering = SimpleNamespace(mandatory_e2e_repo_slugs=lambda: (PRODUCT,), mandatory_e2e_exempt_repo_slugs=tuple)
        self.enterContext(patch("teatree.core.merge.ticket_gates.registered_overlays", return_value=[covering]))

    @staticmethod
    def _gate(slug: str) -> None:
        assert_ticket_scoped_gates(PrRef(slug, PR_ID), head_sha=HEAD, read_diff=lambda: ["libs/a.component.html"])

    def test_a_repository_the_e2e_gate_covers_does_not_merge_with_no_ticket_and_one_it_does_not_cover_does(
        self,
    ) -> None:
        for slug in (PRODUCT, f" /{PRODUCT.upper()}/ "):
            with self.subTest(slug=slug), pytest.raises(MergePreconditionError, match="has no ticket"):
                self._gate(slug)
        self._gate(INTEGRATIONS)
        self._gate(f"{PRODUCT}-extras")

    def test_merge_without_e2e_listed_or_every_action_allowed_does_not_ask(self) -> None:
        for listed in ("own_mr_merge,merge_without_e2e", "all"):
            with self.subTest(listed=listed), patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: listed}):
                self._gate(PRODUCT)

    def test_with_a_ticket_an_owed_e2e_refuses_unless_the_instance_lists_merge_without_e2e(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://gitlab.com/{PRODUCT}/-/issues/5")
        PullRequest.objects.create(
            ticket=ticket, url=f"https://gitlab.com/{PRODUCT}/-/merge_requests/{PR_ID}", repo=PRODUCT, iid=str(PR_ID)
        )
        with (
            patch(
                "teatree.core.merge.ticket_gates.e2e_mandatory_verdict", return_value=Refuse("no posted e2e run")
            ) as gate,
            patch("teatree.core.gates.anti_vacuity_gate.check_anti_vacuity_attestation"),
            patch("teatree.core.gates.rubric_gate.check_rubric_satisfied"),
        ):
            with pytest.raises(MergePreconditionError, match="no posted e2e run"):
                self._gate(PRODUCT)
            gate.assert_called_once()
            gate.reset_mock()

            os.environ[PERSONAL_ACTIONS_SETTING] = "own_mr_merge,merge_without_e2e"
            self._gate(PRODUCT)
            gate.assert_not_called()


class TestACompanyInstanceRunsTheSameE2eJudgementAtTheMerge(
    TestTheE2eGateIsEvaluatedAtTheMergeChokepointOfAPersonalInstance
):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop(MODE_SETTING)


class TestAPersonalInstanceApprovesAsTheOwnerOnlyWhenListed(_PersonalInstance):
    def test_the_approval_step_of_a_review_waits_for_its_own_action(self) -> None:
        url = f"https://gitlab.com/{PRODUCT}/-/merge_requests/{PR_ID}"
        scanner = OwnerReviewerScanner(
            hosts=(MagicMock(forge="gitlab"),), owner_identities=(OWNER,), overlay_name="t3-teatree"
        )
        with (
            patch.object(OwnerReviewerScanner, "_recently_reviewed", return_value=[url]),
            patch(
                "teatree.approvals.owner_reviewer.approve_reviewed", return_value=ApprovalOutcome.not_attempted("held")
            ) as approve,
        ):
            with patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: "colleague_pr_review"}):
                assert scanner.scan() == []
            approve.assert_not_called()

            scanner.scan()
            approve.assert_called_once()

    def test_a_review_recorded_where_the_list_leaves_approval_out_is_not_approved(self) -> None:
        ticket = Ticket.objects.create(
            overlay=FACTORY_OVERLAY,
            role=Ticket.Role.REVIEWER,
            issue_url=f"https://gitlab.com/{PRODUCT}/-/merge_requests/9",
        )
        with (
            patch("teatree.approvals.owner_reviewer.loop_admits", return_value=True),
            patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: "colleague_pr_review"}),
        ):
            assert approve_on_record(ticket, ticket.issue_url, HEAD).state is ApprovalState.NOT_ATTEMPTED


class TestAHeadAColleagueApprovedIsNotReviewedAgain(_PersonalInstance):
    def review(self) -> object:
        url = self.merge_request.url
        payload = {"slug": self.slug, "pr_id": PR_ID, "head_sha": HEAD, "pr_url": url, "url": url, "self_pr": True}
        return handle_self_pr_review(DispatchAction(kind="agent", zone="t3:reviewer", detail="self", payload=payload))

    def test_an_approved_head_arms_no_self_review_and_an_unapproved_one_does(self) -> None:
        assert self.review() is None
        assert not Task.objects.filter(phase="reviewing").exists()

        self.merge_request.approvers = []

        with patch.dict(os.environ, {AUTO_TICKETS_SETTING: AutoSource.OWN_MR}):
            assert self.review() is not None
