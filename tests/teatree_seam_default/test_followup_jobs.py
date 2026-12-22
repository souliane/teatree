"""The factory's follow-up scanners act on each merge request through the host of the forge that serves it."""

from unittest.mock import MagicMock, patch

import pytest

from teatree.approvals.owner_reviewer import OwnerReviewerScanner
from teatree.colleague_review.review_rerequest import ReviewReRequestScanner
from teatree.core.backend_factory import OverlayBackends
from teatree.core.models import ReviewRequestPost
from teatree.merge_gates.own_mr_merge import OwnMrMergeScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.followup_jobs import factory_followup_scanners
from teatree.seam_default.overlay import DefaultOverlay
from tests._github_factory_kit import GITHUB_FACTORY, declare_github_factory

pytestmark = pytest.mark.django_db  # ast-grep-ignore: ac-django-no-pytest-django-db

_GITHUB_PR = f"https://github.com/{GITHUB_FACTORY}/pull/12"
_GITLAB_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/7"


def _host(forge: str) -> MagicMock:
    host = MagicMock(forge=forge)
    host.list_my_prs.return_value = []
    return host


def _scanner[S](kind: type[S], *hosts: MagicMock) -> S:
    backend = OverlayBackends(name=FACTORY_OVERLAY, hosts=hosts, messaging=MagicMock(), overlay=DefaultOverlay())
    [scanner] = [scanner for scanner in factory_followup_scanners(backend) if isinstance(scanner, kind)]
    return scanner


@pytest.fixture(autouse=True)
def _github_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_github_factory(monkeypatch)


class TestEachMergeRequestIsActedOnThroughItsOwnForge:
    def test_a_reviewed_github_pull_request_is_approved_with_the_github_host(self) -> None:
        gitlab, github = _host("gitlab"), _host("github")
        scanner = _scanner(OwnerReviewerScanner, gitlab, github)
        scanner.owner_identities = ("the-owner",)

        with (
            patch.object(OwnerReviewerScanner, "_recently_reviewed", return_value=[_GITHUB_PR, _GITLAB_MR]),
            patch("teatree.approvals.owner_reviewer.approve_reviewed") as approve,
        ):
            scanner.scan()

        assert [(call.args[0], call.kwargs["host"]) for call in approve.call_args_list] == [
            (_GITHUB_PR, github),
            (_GITLAB_MR, gitlab),
        ]

    def test_a_review_request_on_github_is_judged_with_the_github_host(self) -> None:
        gitlab, github = _host("gitlab"), _host("github")
        ReviewRequestPost.objects.create(
            mr_url=_GITHUB_PR, overlay=FACTORY_OVERLAY, slack_channel_id="C0REVIEW", slack_thread_ts="1.000100"
        )
        scanner = _scanner(ReviewReRequestScanner, gitlab, github)

        with (
            patch("teatree.colleague_review.review_rerequest.mr_url_is_reviewed_by_factory", return_value=False),
            patch("teatree.colleague_review.review_rerequest.is_self_authored", return_value=False) as authored,
        ):
            scanner.scan()

        assert [call.args[1] for call in authored.call_args_list] == [github]

    def test_the_owner_merge_loop_lists_nothing_where_no_host_serves_its_repositories(self) -> None:
        github = _host("github")

        with (
            patch("teatree.merge_gates.own_mr_merge.open_renovates", return_value=[]) as renovates,
            patch("teatree.merge_gates.own_mr_merge.open_bot_requests", return_value=[]) as bot_requests,
        ):
            _scanner(OwnMrMergeScanner, github).scan()

        assert (renovates.call_count, bot_requests.call_count, github.list_my_prs.call_count) == (0, 0, 0)

    def test_the_owner_merge_loop_lists_on_the_gitlab_host_beside_a_github_one(self) -> None:
        gitlab, github = _host("gitlab"), _host("github")

        with patch("teatree.merge_gates.own_mr_merge.open_renovates", return_value=[]) as renovates:
            _scanner(OwnMrMergeScanner, gitlab, github).scan()

        assert [call.args[0] for call in renovates.call_args_list] == [gitlab]
