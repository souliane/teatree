# test-path: cross-cutting — the personal merge rule, the keystone and the GitHub merge write for a GitHub pull request.
"""A personal instance merges the owner's GitHub pull request on an order or an approval: green, bound to its head."""

import json
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import httpx
import pytest
from django.contrib.auth import get_user_model

from teatree.approvals.owner_merge_scope import owner_merge_scope
from teatree.backends.github import GitHubCodeHost
from teatree.backends.github.merge_reads import MERGE_REFUSED
from teatree.core.backend_protocols import DraftState, PrMessage
from teatree.core.merge import merge_ticket_pr
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.execution import execute_bound_merge
from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models import MergeClear, PullRequest, Ticket
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.core.owner_order import owner_order
from teatree.deployment_mode import MODE_SETTING, SWITCHES
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.ops.models import Operator
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import FakeSlackLog
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._second_opinion_kit import second_opinion_allows
from tests._source_activity_kit import declare_factory_logins
from tests.factories import waive_rubric
from tests.teatree_core.conftest import record_merge_prerequisites_for_test, seed_merge_safe_verdict
from tests.teatree_forge_writes.test_admin_merge_approval import _EveryOtherGateMet

if TYPE_CHECKING:
    from teatree.core.merge.ci_rollup import CodeHostQuery

SLUG = "acme-gh/factory"
PR_ID = 7
PR_URL = f"https://github.com/{SLUG}/pull/{PR_ID}"
HEAD = "a" * 40
MERGED = "b" * 40
OWNER, OWNER_ON_GITHUB = "the-owner", "the-owner-gh"
_PULL = f"/repos/{SLUG}/pulls/{PR_ID}"
_MERGE = f"PUT {_PULL}/merge"
NODE = "PR_kwDOexample7"
ISSUE_URL = f"https://github.com/{SLUG}/issues/40"


_RULES = f"/repos/{SLUG}/rules/branches/main"
_PROTECTION = f"/repos/{SLUG}/branches/main/protection/required_pull_request_reviews"
_UNREADABLE = {"errors": [{"message": "Something went wrong"}]}


def _threads(*resolved: bool) -> object:
    nodes = [{"id": f"T{n}", "isResolved": state, "comments": {"nodes": []}} for n, state in enumerate(resolved)]
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
    return {"data": {"repository": {"pullRequest": {"reviewThreads": page}}}}


def _decision(decision: str | None) -> object:
    return {"data": {"repository": {"pullRequest": {"reviewDecision": decision}}}}


def queue_standing(
    *, queued: bool, entry: dict[str, object] | None = None, removed: dict[str, object] | None = None, head: str = ""
) -> object:
    pull = {
        "id": NODE,
        "headRefOid": head or HEAD,
        "isMergeQueueEnabled": queued,
        "mergeQueueEntry": entry,
        "timelineItems": {"nodes": [removed] if removed else []},
    }
    return {"data": {"repository": {"pullRequest": pull}}}


def _closes(issue_url: str) -> object:
    links = {"nodes": [{"url": issue_url}], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    pull = {
        "baseRefName": "main",
        "baseRepository": {"defaultBranchRef": {"name": "main"}},
        "closingIssuesReferences": links,
    }
    return {"data": {"repository": {"pullRequest": pull}}}


def review(login: str, state: str = "APPROVED", *, commit: str = HEAD, association: str = "COLLABORATOR") -> dict:
    return {"user": {"login": login}, "state": state, "commit_id": commit, "author_association": association}


class _PersonalGitHubInstance(_EveryOtherGateMet):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        for name in SWITCHES:
            os.environ.pop(name, None)
        self.enterContext(declaring([entry("factory", SLUG, forge="github")], factory_repo="factory"))
        self.enterContext(patch("teatree.forge_client.github_pull_request.read_token", return_value=TOKEN))
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle=OWNER, role="admin", slack_id="U0THEOWNER", holds_merge_pool=True)
        person = get_user_model().objects.create(username="the-owner-person")
        OperatorIdentity.objects.create(user=person, platform="gitlab", handle=OWNER)
        OperatorIdentity.objects.create(user=person, platform="github", handle=OWNER_ON_GITHUB)
        self.author, self.reviews, self.open_threads = OWNER_ON_GITHUB, [], False
        self.decision: object = _decision(None)
        self.github = FakeGitHub(graphql=self._graphql)
        self.enterContext(self.github.serving())
        self.query = cast(
            "CodeHostQuery",
            SimpleNamespace(
                ref=PrRef(SLUG, PR_ID, "github"),
                backend=GitHubCodeHost(token=TOKEN),
                pr_changed_paths=lambda: ["docs/smoke.md"],
                pr_draft_state=lambda: DraftState.NOT_DRAFT,
                required_checks_status=lambda: "green",
                pr_message=lambda: PrMessage(title="docs: smoke run", body="The run's rubric."),
                pr_web_url=lambda: PR_URL,
            ),
        )
        self.enterContext(patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", return_value=self.query))

    def _graphql(self, query: str, _variables: dict[str, object]) -> object:
        if "isMergeQueueEnabled" in query:
            return queue_standing(queued=False)
        if "closingIssuesReferences" in query:
            return _closes(ISSUE_URL)
        return self.decision if "reviewDecision" in query else _threads(*([False] if self.open_threads else []))

    def _serve(self) -> None:
        pull = {
            "number": PR_ID,
            "node_id": NODE,
            "html_url": PR_URL,
            "state": "open",
            "draft": False,
            "user": {"login": self.author, "type": "User"},
            "head": {"sha": HEAD, "ref": "dev/smoke"},
            "base": {"ref": "main"},
            "title": "docs: smoke run",
            "body": "",
        }
        self.github.answer("GET", f"/repos/{SLUG}", {"full_name": SLUG})
        self.github.answer("GET", _PULL, pull)
        self.github.answer("GET", f"/repos/{SLUG}/issues/{PR_ID}", {**pull, "pull_request": {"url": PR_URL}})
        self.github.answer("GET", f"{_PULL}/reviews?per_page=100", self.reviews)
        self.github.answer("GET", "/user", {"login": OWNER_ON_GITHUB})
        self.github.answer("PUT", f"{_PULL}/merge", {"sha": MERGED, "merged": True})

    def merge(self) -> str:
        self._serve()
        return execute_bound_merge(ref=self.query.ref, expected_head_oid=HEAD, query=self.query)

    def merge_sent(self) -> list[dict[str, object]]:
        return [json.loads(request.content) for request in self.github.requests if request.method == "PUT"]

    def refused(self, *, saying: str) -> None:
        with pytest.raises(MergePreconditionError, match=saying):
            self.merge()
        assert self.merge_sent() == []

    def order(self) -> None:
        OwnerGrant.objects.record(
            quote="merge it",
            source="slack:D1:1.000100",
            recorded_by="slack-listener:U0THEOWNER",
            scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=PR_URL),
            witness=GrantWitness(quote_found=True),
        )


class TestAPersonalInstanceMergesTheOwnersGitHubPullRequest(_PersonalGitHubInstance):
    def test_his_recorded_order_naming_the_pull_request_merges_it_bound_to_the_head(self) -> None:
        self.order()

        assert owner_order(PR_URL) is not None
        assert self.merge() == MERGED
        [sent] = self.merge_sent()
        assert (sent["sha"], sent["merge_method"], sent["commit_title"]) == (HEAD, "squash", "docs: smoke run")

    def test_a_colleagues_approval_of_the_head_merges_it(self) -> None:
        self.reviews = [review("a-colleague")]

        assert self.merge() == MERGED

    def test_without_his_order_or_a_colleagues_approval_of_the_head_nothing_merges(self) -> None:
        cases = {
            "nobody approved": [],
            "an approval of an older head": [review("a-colleague", commit="o" * 40)],
            "only the owner approved": [review(OWNER_ON_GITHUB, association="OWNER")],
            "only a bot approved": [review("helper[bot]")],
        }
        for case, reviews in cases.items():
            with self.subTest(case=case):
                self.reviews = reviews
                self.refused(saying="no colleague approved it")

    def test_checks_that_are_not_green_hold_it_even_with_his_order(self) -> None:
        self.order()
        for verdict in ("pending", "failed", "unreadable"):
            with self.subTest(verdict=verdict):
                self.query.required_checks_status = lambda verdict=verdict: verdict
                self.refused(saying=verdict)

    def test_an_open_review_thread_holds_it_even_with_his_order(self) -> None:
        self.order()
        self.open_threads = True

        self.refused(saying="a review thread is unresolved")

    def test_another_persons_pull_request_is_not_merged_without_his_order(self) -> None:
        self.author = "a-colleague"
        self.reviews = [review("a-second-colleague")]

        self.refused(saying="its author is not the owner")


class TestTheOwnersOwnPullRequestIsHisOrHisFactorysLogins(_PersonalGitHubInstance):
    def test_a_pull_request_whose_author_only_looks_like_a_bot_is_not_his_without_his_order(self) -> None:
        self.author, self.reviews = "a-release-bot", [review("a-colleague")]

        self.refused(saying="its author is not the owner")

    def test_a_pull_request_by_a_login_the_factory_declares_on_github_is_his(self) -> None:
        declare_factory_logins(self, {"github.com": ["factory-gh"]})
        self.author, self.reviews = "factory-gh", [review("a-colleague")]

        assert self.merge() == MERGED


class TestOnlyAReviewerWhoCanWriteTheRepositoryApproves(_PersonalGitHubInstance):
    def test_an_approval_by_someone_without_write_access_does_not_count(self) -> None:
        for association in ("CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "NONE"):
            with self.subTest(association=association):
                self.reviews = [review("a-passer-by", association=association)]
                self.refused(saying="no colleague approved it")

    def test_an_organization_members_approval_counts_as_a_collaborators_does(self) -> None:
        self.reviews = [review("a-colleague", association="MEMBER")]

        assert self.merge() == MERGED


class TestGitHubsOwnReviewStateHoldsTheMerge(_PersonalGitHubInstance):
    def test_an_outstanding_change_request_holds_it_even_with_his_order(self) -> None:
        self.order()
        self.reviews = [review("a-colleague", "CHANGES_REQUESTED", commit="o" * 40), review("a-second-colleague")]

        self.refused(saying="asked for changes")

    def test_github_answering_changes_requested_holds_it_even_with_his_order(self) -> None:
        self.order()
        self.decision = _decision("CHANGES_REQUESTED")

        self.refused(saying="asked for changes")

    def test_a_later_approval_by_the_reviewer_who_asked_for_changes_lifts_the_request(self) -> None:
        self.reviews = [review("a-colleague", "CHANGES_REQUESTED", commit="o" * 40), review("a-colleague")]

        assert self.merge() == MERGED

    def test_an_approval_short_of_the_reviews_the_branch_requires_does_not_merge(self) -> None:
        self.decision = _decision("REVIEW_REQUIRED")
        self.github.answer("GET", _PROTECTION, {"required_approving_review_count": 2})
        self.reviews = [review("a-colleague")]

        self.refused(saying="no colleague approved it")

    def test_github_deciding_the_reviews_are_in_merges_on_one_counted_approval(self) -> None:
        self.decision = _decision("APPROVED")
        self.github.answer("GET", _PROTECTION, {"required_approving_review_count": 2})
        self.reviews = [review("a-colleague")]

        assert self.merge() == MERGED

    def test_a_review_decision_github_does_not_answer_refuses_even_with_his_order(self) -> None:
        self.order()
        self.decision = _UNREADABLE

        self.refused(saying="could not be read")

    def test_a_required_review_count_that_cannot_be_read_refuses(self) -> None:
        self.github.answer("GET", _RULES, {"message": "Server Error"}, status=500)
        self.github.answer("GET", _PROTECTION, {"message": "Server Error"}, status=500)
        self.reviews = [review("a-colleague")]

        self.refused(saying="could not be read")


class TestTheGitHubMergeWriteIsOnlyTheOneTheGateDecided(_PersonalGitHubInstance):
    def test_the_merge_scope_asks_no_forge_writer_of_an_instance_that_merges_as_its_owner(self) -> None:
        with owner_merge_scope(SLUG):
            pass

    def test_a_merge_sent_outside_the_keystone_is_refused_before_any_request(self) -> None:
        self._serve()

        result = GitHubCodeHost(token=TOKEN).merge_pr_squash_bound(
            slug=SLUG, pr_id=PR_ID, expected_head_oid=HEAD, message=PrMessage(title="t", body="")
        )

        assert (result.returncode, MERGE_REFUSED in result.stderr, self.merge_sent()) == (4, True, [])

    def test_a_head_that_moved_on_github_is_not_merged(self) -> None:
        self.order()
        self._serve()
        self.github.rest[_MERGE] = httpx.Response(409, json={"message": "Head branch was modified"})

        with pytest.raises(MergePreconditionError):
            execute_bound_merge(ref=self.query.ref, expected_head_oid=HEAD, query=self.query)


class TestTheSmokePullRequestLandsThroughItsTicketMergeStep(_PersonalGitHubInstance):
    def _cleared(self) -> MergeClear:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=ISSUE_URL, state=Ticket.State.REVIEW_REQUESTED)
        merged = {"html_url": PR_URL, "state": "closed", "pull_request": {"merged_at": "2026-12-17T10:00:00Z"}}
        self.github.answer(
            "GET",
            f"/repos/{SLUG}/issues/40/timeline?per_page=100",
            [{"event": "cross-referenced", "source": {"issue": merged}}],
        )
        waive_rubric(ticket)
        record_merge_prerequisites_for_test(ticket, HEAD)
        PullRequest.objects.create(ticket=ticket, overlay=ticket.overlay, url=PR_URL, repo=SLUG, iid=str(PR_ID))
        seed_merge_safe_verdict(slug=SLUG, pr_id=PR_ID, sha=HEAD)
        scanned = self.query.pr_message()
        live = {
            "live_head_sha": lambda: HEAD,
            "pr_merge_state": lambda: PrMergeState(state="OPEN", merge_commit_oid=""),
            "pr_message": lambda: PrMessage(title=scanned.title, body=scanned.body, url=PR_URL),
        }
        self.query = cast("CodeHostQuery", SimpleNamespace(**{**vars(self.query), **live}))
        self.enterContext(patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", return_value=self.query))
        self.enterContext(second_opinion_allows())
        return MergeClear.objects.create(
            ticket=ticket,
            pr_id=PR_ID,
            slug=SLUG,
            reviewed_sha=HEAD,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

    def test_its_clear_merges_on_github_under_his_order_with_no_one_at_the_keyboard(self) -> None:
        clear = self._cleared()
        self.order()
        self._serve()

        outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        clear.refresh_from_db()
        assert (outcome.merged_sha, outcome.ticket_state) == (MERGED, Ticket.State.MERGED)
        assert clear.consumed_at is not None
        [sent] = self.merge_sent()
        assert sent["sha"] == HEAD

    def test_without_his_order_or_a_colleagues_approval_its_clear_does_not_merge(self) -> None:
        clear = self._cleared()
        self._serve()

        with pytest.raises(MergePreconditionError, match="no colleague approved it"):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        assert self.merge_sent() == []
