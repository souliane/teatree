from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from teatree.config import UserSettings
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.self_pr_gitlab import GitLabSelfPrApi
from teatree.seam_default.credentials import FACTORY_OVERLAY

_SLUG = "example-group/tooling/billingapi"
_TOKEN_HOLDER = "factory-bot"
_OWNER = "the-owner"


def _host_that_lists_nothing() -> MagicMock:
    host = MagicMock()
    host.get_repo.return_value = {}
    host.current_user.return_value = _TOKEN_HOLDER
    host.list_prs.return_value = []
    return host


def _author_the_self_review_lists(host: MagicMock) -> str:
    GitLabSelfPrApi()._read(host, slug=_SLUG)
    return host.list_prs.call_args.kwargs["author"]


class TestTheSelfReviewListsTheOwnersMergeRequestsNotTheTokenHolders(SimpleTestCase):
    def setUp(self) -> None:
        self.review = get_overlay(FACTORY_OVERLAY)

    def test_the_author_the_overlay_names_is_the_one_listed(self) -> None:
        with patch.object(self.review, "self_review_author", MagicMock(return_value=_OWNER)):
            assert _author_the_self_review_lists(_host_that_lists_nothing()) == _OWNER

    def test_core_lists_the_token_holders_merge_requests_when_no_overlay_answers(self) -> None:
        with patch.object(self.review, "self_review_author", None):
            assert _author_the_self_review_lists(_host_that_lists_nothing()) == _TOKEN_HOLDER

    def test_the_hook_answers_the_owners_first_alias_and_the_token_holder_when_there_is_none(self) -> None:
        settings = "teatree.approvals.self_review_author.get_effective_settings"
        host = _host_that_lists_nothing()
        with patch(settings, return_value=UserSettings(user_identity_aliases=[f" {_OWNER} ", "other"])):
            assert self.review.self_review_author(host) == _OWNER
        with patch(settings, return_value=UserSettings(user_identity_aliases=[])):
            assert self.review.self_review_author(host) == _TOKEN_HOLDER
