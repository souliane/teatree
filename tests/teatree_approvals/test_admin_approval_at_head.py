"""An approval GitLab accepts at the head lets the factory merge its own merge request, with no registry row."""

from unittest.mock import patch

from django.test import TestCase

from teatree.approvals.admin_merge_approval import admin_approval_at_head
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from tests._fake_gitlab_merge_request import AFTER_PUSH, BEFORE_PUSH, HEAD, FakeMergeRequest, approval
from tests._source_activity_kit import declare_factory_logins

SLUG = "example-group/tooling/example-factory"
URL = f"https://gitlab.com/{SLUG}/-/merge_requests/957"


class TestAnApprovalAtTheHeadOfTheFactorysOwnMergeRequest(TestCase):
    def setUp(self) -> None:
        declare_factory_logins(self, {"gitlab.com": ["factory-bot"]})
        self.merge_request = FakeMergeRequest(URL, author="the-author")
        self.enterContext(patch.object(GitLabMergeRequest, "for_url", side_effect=lambda _url: self.merge_request))

    def _approved(self, *approvers: dict) -> str:
        self.merge_request.approvers = list(approvers)
        return admin_approval_at_head(SLUG, 957, HEAD)

    def test_a_person_gitlab_accepts_at_the_head_counts_with_no_registry_row(self) -> None:
        assert self._approved(approval("a-reviewer", AFTER_PUSH)) == "gitlab:a-reviewer"

    def test_the_author_the_token_account_a_bot_and_an_approval_before_the_push_never_count(self) -> None:
        cases = {
            "the author": approval("the-author", AFTER_PUSH),
            "the account the factory's token signs in as": approval("factory-bot", AFTER_PUSH),
            "a bot account": approval("a-release-bot", AFTER_PUSH),
            "an approval of an earlier head": approval("a-reviewer", BEFORE_PUSH),
        }
        for case, given in cases.items():
            with self.subTest(case=case):
                assert self._approved(given) == ""


GITHUB_SLUG = "example-group/example-factory"


class TestAnApprovalAtTheHeadOfAGitHubPullRequest(TestCase):
    def setUp(self) -> None:
        declare_factory_logins(self, {"github.com": ["factory-bot"]})
        self.reviews: list[dict] = []
        self.writers = {"a-reviewer", "the-author", "factory-bot", "release-helper[bot]"}
        module = "teatree.forge_client.github_pull_request"
        self.enterContext(patch(f"{module}.read_token", return_value="not-a-real-token"))
        self.enterContext(patch(f"{module}.api_get", side_effect=self._answer))
        self.enterContext(patch(f"{module}.api_get_paginated", side_effect=lambda _endpoint, **_: self.reviews))

    @staticmethod
    def _answer(_endpoint: str, **_: object) -> dict:
        return {"state": "open", "head": {"sha": HEAD, "ref": "a-change"}, "user": {"login": "the-author"}}

    def _approved(self, login: str, *, kind: str = "User", commit: str = HEAD) -> str:
        association = "COLLABORATOR" if login in self.writers else "NONE"
        self.reviews = [
            {
                "user": {"login": login, "type": kind},
                "author_association": association,
                "state": "APPROVED",
                "commit_id": commit,
            }
        ]
        return admin_approval_at_head(GITHUB_SLUG, 957, HEAD, forge="github")

    def test_a_person_with_write_access_who_approved_the_head_counts(self) -> None:
        assert self._approved("a-reviewer") == "github:a-reviewer"

    def test_the_author_the_token_account_a_bot_an_account_without_write_access_and_an_earlier_head_never_count(
        self,
    ) -> None:
        cases = {
            "the author": {"login": "the-author"},
            "the account the factory's token signs in as": {"login": "factory-bot"},
            "a bot account": {"login": "release-helper[bot]", "kind": "Bot"},
            "an account without write access to the repository": {"login": "a-visitor"},
            "an approval of an earlier head": {"login": "a-reviewer", "commit": "0" * 40},
        }
        for case, given in cases.items():
            with self.subTest(case=case):
                assert self._approved(**given) == ""
