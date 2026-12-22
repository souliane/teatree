"""A factory-repo merge leaves the approval to GitLab's own rules; a product merge waits for a colleague's."""

from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.config.repos_row import RepoAction, allows
from teatree.core.backend_protocols import DraftState, ForgeMergeResult, PrMessage
from teatree.core.merge.execution import execute_bound_merge
from teatree.core.modelkit.card_subject import COLLEAGUE_REFUSAL, CardSubject
from teatree.core.models import ConfigSetting, DeferredQuestion, MergeClear, PullRequest, ReviewVerdict, Ticket
from teatree.core.models.deferred_question import DeferredQuestionError
from teatree.core.models.owner_card_subject import merge_request_subject
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError
from teatree.forge_writer.rules.rest import OWNER_KINDS
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient
from teatree.loop.scanners.pr_sweep_ports import BoundMergeResult
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.utils.pr_ref import PrRef
from tests._admin_merge_kit import merge_cards
from tests._factory_owned import SRC_ROOT, instance_sources
from tests._fake_gitlab_merge_request import AFTER_PUSH, BEFORE_PUSH, HEAD, FakeMergeRequest, approval
from tests._merge_paths import builds_a_merge_path
from tests._owner_channel import OWNER_CARD
from tests._source_activity_kit import declare_factory_logins

if TYPE_CHECKING:
    from teatree.core.merge.ci_rollup import CodeHostQuery

SLUG = "example-group/tooling/example-factory"
URL = f"https://gitlab.com/{SLUG}/-/merge_requests/7"
REF = PrRef(SLUG, 7, "gitlab")
_MET_EARLIER = (
    "teatree.core.merge.execution.assert_merge_provenance_trusted",
    "teatree.core.merge.execution.assert_review_verdict_gate",
    "teatree.core.merge.execution.assert_no_active_review_lock",
    "teatree.core.merge.execution.assert_ticket_scoped_gates",
    "teatree.core.gates.merge_quality_gate.assert_merge_quality_verdict",
    "teatree.core.merge.uncleared_merge.assert_factory_judgement",
    "teatree.core.gates.review_note_gate.assert_review_note_published",
)


class _Forge:
    def __init__(self) -> None:
        self.merged: list[str] = []

    def merge_pr_squash_bound(self, *, expected_head_oid: str, **_: object) -> ForgeMergeResult:
        self.merged.append(expected_head_oid)
        return ForgeMergeResult(returncode=0, stdout="", stderr="", merged_sha=expected_head_oid)

    @staticmethod
    def current_user() -> str:
        return "factory-bot"


class _EveryOtherGateMet(TestCase):
    def setUp(self) -> None:
        self.forge = _Forge()
        self.merge_request = FakeMergeRequest(URL, title="Wire the widget rollout")
        for gate in _MET_EARLIER:
            self.enterContext(patch(gate))
        self.enterContext(
            patch(
                "teatree.core.gates.merge_message_gate.scanned_merge_message", side_effect=lambda _ref, message: message
            )
        )
        self.enterContext(patch.object(GitLabMergeRequest, "for_url", side_effect=lambda _url: self.merge_request))
        self.query = cast(
            "CodeHostQuery",
            SimpleNamespace(
                ref=REF,
                backend=self.forge,
                pr_changed_paths=lambda: ["src/teatree/ops/feature.py"],
                pr_draft_state=lambda: DraftState.NOT_DRAFT,
                required_checks_status=lambda: "green",
                pr_message=lambda: PrMessage(title="feat: a change", body=""),
                pr_web_url=lambda: URL,
            ),
        )

    @staticmethod
    def _admins() -> None:
        Operator.objects.update(holds_merge_pool=False)
        Operator.objects.create(gitlab_handle="an-admin", slack_id="U-AN-ADMIN", role=OperatorRole.ADMIN)
        Operator.objects.update_or_create(
            gitlab_handle="the-owner",
            defaults={"slack_id": "U-OWNER", "role": OperatorRole.ADMIN, "holds_merge_pool": True},
        )


class TestAFactoryRepoMergeLeavesTheApprovalToGitLab(_EveryOtherGateMet):
    def _merge(self, head: str = HEAD) -> str:
        return execute_bound_merge(ref=REF, expected_head_oid=head, query=self.query)

    def _sweep_merge(self, head: str = HEAD) -> BoundMergeResult:
        with patch("teatree.core.merge.uncleared_merge.CodeHostQuery.for_ref", return_value=self.query):
            return GlabPrApiClient().merge_pr_bound(slug=SLUG, pr_id=7, expected_head_oid=head)

    def test_with_no_admin_approval_and_no_card_the_ticket_merge_goes_through(self) -> None:
        assert self._merge() == HEAD
        assert self.forge.merged == [HEAD]
        assert merge_cards() == []

    def test_with_no_admin_approval_the_pr_sweep_solo_merge_goes_through(self) -> None:
        result = self._sweep_merge()

        assert (result.merged, result.waiting) == (True, False)
        assert merge_cards() == []

    def test_every_factory_repo_and_no_product_repo_skips_the_admin_approval(self) -> None:
        assert bot_authored_slugs()
        assert all(allows(slug.upper(), RepoAction.WRITE_AS_BOT, forge="gitlab") for slug in bot_authored_slugs())
        assert not allows("example-group/example-product", RepoAction.WRITE_AS_BOT, forge="gitlab")


class TestAMergeRequestOnlyAReviewerTicketHolds(TestCase):
    def _reviewed(self, slug: str) -> str:
        url = f"https://gitlab.com/{slug}/-/merge_requests/213"
        Ticket.objects.create(overlay="t3-teatree", issue_url=url, role=Ticket.Role.REVIEWER)
        return url

    def test_in_a_repo_the_factory_authors_it_stays_a_colleagues_and_a_card_about_it_is_refused(self) -> None:
        for slug in sorted(bot_authored_slugs()):
            with self.subTest(slug=slug):
                url = self._reviewed(slug)
                card = replace(OWNER_CARD, about=CardSubject.merge_request(url, "Fetch the exchange table"))

                with pytest.raises(DeferredQuestionError, match=COLLEAGUE_REFUSAL):
                    DeferredQuestion.record("May I merge this merge request?", card=card)

                assert merge_request_subject(url).colleague is True

    def test_in_a_product_repo_it_stays_a_colleagues_and_a_card_about_it_is_refused(self) -> None:
        url = self._reviewed("example-group/example-product")
        card = replace(OWNER_CARD, about=CardSubject.merge_request(url, "Show the price table"))

        with pytest.raises(DeferredQuestionError, match=COLLEAGUE_REFUSAL):
            DeferredQuestion.record("May I merge this merge request?", card=card)

        assert merge_request_subject(url).colleague is True


PRODUCT_SLUG = "example-group/example-client"
PRODUCT_REF = PrRef(PRODUCT_SLUG, 90, "gitlab")


class TestAProductMergeWaitsForAColleagueAtTheHeadAndNeverForTheAdmin(_EveryOtherGateMet):
    def setUp(self) -> None:
        super().setUp()
        declare_factory_logins(self, {"gitlab.com": ["factory-bot"]})
        self.merge_request = FakeMergeRequest(f"https://gitlab.com/{PRODUCT_SLUG}/-/merge_requests/90")
        self.query = cast("CodeHostQuery", SimpleNamespace(**{**vars(self.query), "ref": PRODUCT_REF}))
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="the-owner", role="admin", slack_id="U0THEOWNER", holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="A-Colleague", role="admin", slack_id="U0COLLEAGUE")

    def _sweep_merge(self, head: str = HEAD) -> BoundMergeResult:
        with patch("teatree.core.merge.uncleared_merge.CodeHostQuery.for_ref", return_value=self.query):
            return GlabPrApiClient().merge_pr_bound(slug=PRODUCT_SLUG, pr_id=90, expected_head_oid=head)

    def test_a_colleague_approval_at_the_head_merges_it_with_no_admin_decision_and_no_merge_card(self) -> None:
        self.merge_request.approvers = [approval("a-colleague", AFTER_PUSH)]

        assert self._sweep_merge().merged
        assert self.forge.merged == [HEAD]
        assert merge_cards() == []

    def test_with_full_autonomy_no_colleague_approval_at_the_head_merges_nothing(self) -> None:
        cases = {
            "nobody approved": [],
            "a colleague approval older than the head": [approval("a-colleague", BEFORE_PUSH)],
            "only the factory's own login approved": [approval("factory-bot", AFTER_PUSH)],
            "only the owner approved": [approval("the-owner", AFTER_PUSH)],
            "only a bot account approved": [approval("a-release-bot", AFTER_PUSH)],
        }
        for case, approvers in cases.items():
            with self.subTest(case=case):
                self.merge_request.approvers = approvers

                result = self._sweep_merge()

                assert (result.merged, result.waiting) == (False, True)
                assert "no colleague approved it" in result.refusal
        with self.subTest(case="a stored row of the retired human-approval switch"):
            ConfigSetting.objects.set_value("require_human_approval_to_merge", value=False)
            self.merge_request.approvers = []

            result = self._sweep_merge()

            assert (result.merged, result.waiting) == (False, True)
            assert "no colleague approved it" in result.refusal

        assert self.forge.merged == []
        assert merge_cards() == []

    def test_an_approval_gitlab_accepts_at_the_head_counts_with_no_registry_row_for_the_approver(self) -> None:
        Operator.objects.filter(gitlab_handle="A-Colleague").update(role=OperatorRole.COLLABORATOR)
        self.merge_request.approvers = [approval("a-stranger", AFTER_PUSH)]

        assert self._sweep_merge().merged
        assert self.forge.merged == [HEAD]

    def _a_renovate_merge_request(self) -> None:
        Operator.objects.filter(gitlab_handle="A-Colleague").update(role=OperatorRole.COLLABORATOR)
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])
        self._admins()
        self.merge_request.author, self.merge_request.bot = "group_1_bot_abc", True
        self.merge_request.source_branch = "renovate/base-images"
        self.merge_request.approvers = [approval("an-admin", AFTER_PUSH)]

    @staticmethod
    def _a_clean_review(head: str = HEAD) -> None:
        ReviewVerdict.objects.create(
            pr_id=90,
            slug=PRODUCT_SLUG,
            reviewed_sha=head,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer-independent",
            blast_class="logic",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
        )

    def test_a_renovate_merge_request_is_refused_without_a_clean_review_of_its_head(self) -> None:
        self._a_renovate_merge_request()
        self._order(self.merge_request.url)
        self._a_clean_review("a" * 40)

        result = self._sweep_merge()

        assert (result.merged, result.waiting) == (False, True)
        assert "no clean factory review of this Renovate merge request at c0ffee12" in result.refusal
        assert self.forge.merged == []

    def test_a_renovate_merge_request_with_a_clean_review_of_its_head_merges_once_gitlabs_rules_are_met(self) -> None:
        self._a_renovate_merge_request()
        self.merge_request.approvers = [approval("a-stranger", AFTER_PUSH)]
        self._a_clean_review()

        assert self._sweep_merge().merged
        assert self.forge.merged == [HEAD]

    def test_a_clean_review_of_a_head_the_renovate_merge_request_no_longer_holds_does_not_merge_it(self) -> None:
        earlier = "a" * 40
        self._a_renovate_merge_request()
        self._a_clean_review(earlier)

        result = self._sweep_merge(earlier)

        assert (result.merged, result.waiting) == (False, True)
        assert f"no longer holds {earlier[:8]}" in result.refusal
        assert self.forge.merged == []

    def test_a_clean_review_of_the_head_does_not_merge_a_renovate_merge_request_gitlab_still_wants_approved(
        self,
    ) -> None:
        self._a_renovate_merge_request()
        self.merge_request.approvers = []
        self.merge_request.approvals_left = 1
        self._a_clean_review()

        result = self._sweep_merge()

        assert (result.merged, result.waiting) == (False, True)
        assert "the approval rules still require 1 approval(s) at c0ffee12" in result.refusal
        assert self.forge.merged == []

    def test_the_owner_s_approval_does_not_count_on_the_factory_bot_s_merge_request_whoever_signed_its_commits(
        self,
    ) -> None:
        self._admins()
        user = get_user_model().objects.create(username="the-owner", email="boss@example.org")
        Operator.objects.filter(gitlab_handle="the-owner").update(user=user)
        for signed in (
            {"author_name": "Factory Bot", "author_email": "factory-bot@example.org"},
            {"author_name": "Factory Bot", "author_email": "boss@example.org"},
        ):
            with self.subTest(signed=signed):
                self.merge_request.commits_by = [signed]
                self.merge_request.approvers = [approval("the-owner", AFTER_PUSH)]

                result = self._sweep_merge()

                assert (result.merged, result.waiting) == (False, True)
                assert "no colleague approved it" in result.refusal
        assert self.forge.merged == []

    def _order(self, subject: str, *, gates: tuple[str, ...] = (PRODUCT_APPROVAL_GATE,), found: bool = True) -> None:
        OwnerGrant.objects.record(
            quote="approve and merge it",
            source="slack:D1:1.000100",
            recorded_by="slack-listener:U0OWNER",
            scope=GrantScope(gates=gates, subject=subject),
            witness=GrantWitness(quote_found=found),
        )

    def _a_ticket_with_this_and_a_sibling_merge_request(self) -> tuple[Ticket, str]:
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/example-group/tracker/-/work_items/42")
        sibling = f"https://gitlab.com/{PRODUCT_SLUG}/-/merge_requests/91"
        for url, iid in ((self.merge_request.url, "90"), (sibling, "91")):
            PullRequest.objects.create(ticket=ticket, url=url, repo=PRODUCT_SLUG, iid=iid)
        return ticket, sibling

    def test_his_recorded_order_naming_it_merges_it_even_when_it_carries_a_commit_of_his(self) -> None:
        self._admins()
        self._order(self.merge_request.url)
        self.merge_request.commits_by = [{"author_name": "The Owner", "author_email": "the-owner@example.org"}]
        self.merge_request.approvers = [approval("the-owner", AFTER_PUSH)]

        assert self._sweep_merge().merged
        assert self.forge.merged == [HEAD]
        assert merge_cards() == []

    def test_his_recorded_order_passes_the_colleague_gate_with_no_approval_and_no_colleague_registered(self) -> None:
        self._admins()
        Operator.objects.filter(gitlab_handle="A-Colleague").update(role=OperatorRole.COLLABORATOR)
        self._order(self.merge_request.url)
        self.merge_request.approvers = []

        assert self._sweep_merge().merged
        assert self.forge.merged == [HEAD]

    def test_his_order_naming_only_the_ticket_reaches_none_of_its_merge_requests(self) -> None:
        ticket, _sibling = self._a_ticket_with_this_and_a_sibling_merge_request()
        self._admins()
        self._order(ticket.issue_url)
        self.merge_request.approvers = [approval("the-owner", AFTER_PUSH)]

        result = self._sweep_merge()

        assert (result.merged, result.waiting) == (False, True)
        assert "no colleague approved it" in result.refusal
        assert self.forge.merged == []

    def test_his_recorded_order_passes_nothing_while_the_merge_request_cannot_be_read(self) -> None:
        self._order(self.merge_request.url)
        unreadable = MergeRequestUnreadableError(self.merge_request.url, "merge request")

        with patch.object(GitLabMergeRequest, "for_url", side_effect=unreadable):
            result = self._sweep_merge()

        assert (result.merged, result.waiting) == (False, True)
        assert "could not be read" in result.refusal
        assert self.forge.merged == []

    def test_a_merge_request_he_ordered_stays_covered_by_a_new_commit_and_its_checks_still_bind(self) -> None:
        self._order(self.merge_request.url)
        self.merge_request.approvers = []
        new_head = "d" * 40

        assert self._sweep_merge(new_head).merged
        assert self.forge.merged == [new_head]

        self.forge.merged.clear()
        self.query.required_checks_status = lambda: "failed"  # ty: ignore[invalid-assignment]

        assert not self._sweep_merge(new_head).merged
        assert self.forge.merged == []

    def test_his_order_naming_another_merge_request_of_the_same_ticket_does_not_pass_this_one(self) -> None:
        _ticket, sibling = self._a_ticket_with_this_and_a_sibling_merge_request()
        self._admins()
        self._order(sibling)
        self.merge_request.approvers = [approval("the-owner", AFTER_PUSH)]

        result = self._sweep_merge()

        assert (result.merged, result.waiting) == (False, True)
        assert "no colleague approved it" in result.refusal
        assert self.forge.merged == []

    def test_a_grant_that_is_no_order_to_merge_this_one_leaves_it_waiting(self) -> None:
        self._admins()
        self.merge_request.approvers = [approval("the-owner", AFTER_PUSH)]
        cases = {
            "their yes to another card about it": {"subject": self.merge_request.url, "gates": ("*",)},
            "an approval grant naming no merge request or ticket": {"subject": ""},
            "words not found in their source": {"subject": self.merge_request.url, "found": False},
        }
        for case, grant in cases.items():
            with self.subTest(case=case):
                self._order(**grant)

                result = self._sweep_merge()

                assert (result.merged, result.waiting) == (False, True)
                assert "no colleague approved it" in result.refusal
        assert self.forge.merged == []

    def test_another_registered_admin_is_the_independent_approval_of_the_factory_bot_s_merge_request(self) -> None:
        self._admins()
        self.merge_request.commits_by = [{"author_name": "Factory Bot", "author_email": "factory-bot@example.org"}]
        self.merge_request.approvers = [approval("an-admin", AFTER_PUSH)]

        assert self._sweep_merge().merged
        assert self.forge.merged == [HEAD]

    def test_the_owner_does_not_count_on_a_merge_request_the_factory_bot_did_not_write(self) -> None:
        self._admins()
        self.merge_request.author = "a-colleague"
        self.merge_request.approvers = [approval("the-owner", AFTER_PUSH)]

        result = self._sweep_merge()

        assert (result.merged, result.waiting) == (False, True)


_ROUTE_TABLES = frozenset({"forge_writer/urls.py", "utils/forge_write_routes.py"})
_THE_WRITERS_MERGE_VERB = "forge_writer/owner_verbs.py"


def test_the_writers_merge_verb_is_the_only_overlay_module_sending_a_merge_and_the_route_tables_only_name_it() -> None:
    building = {
        path.relative_to(SRC_ROOT).as_posix()
        for path in (*instance_sources(), SRC_ROOT / "utils/forge_write_routes.py")
        if builds_a_merge_path(path.read_text(encoding="utf-8"))
    }

    assert building == {*_ROUTE_TABLES, _THE_WRITERS_MERGE_VERB}
    assert "merge" in OWNER_KINDS
