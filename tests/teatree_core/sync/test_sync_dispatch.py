"""``sync_followup`` runs the GitLab sync backend only: GitHub tokens alone configure nothing.

Covers ``_merge_results`` and the sync dispatch over the configured backends.
"""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from teatree.backends.gitlab.sync import GitLabSyncBackend
from teatree.core.models import Ticket
from teatree.core.sync import _merge_results, sync_followup
from teatree.types import SyncResult
from tests.teatree_core.sync._overlays import (
    _MR_WITH_ISSUE,
    _MR_WITHOUT_ISSUE,
    SyncOverlay,
    _make_mock_client,
    _patch_overlay,
)


class TestMergeResults:
    def test_sums_counts_and_concatenates_errors(self) -> None:
        a = SyncResult(prs_found=3, tickets_created=1, errors=["err-a"])
        b = SyncResult(prs_found=5, tickets_updated=2, errors=["err-b"])
        merged = _merge_results(a, b)
        assert merged.prs_found == 8
        assert merged.tickets_created == 1
        assert merged.tickets_updated == 2
        assert merged.errors == ["err-a", "err-b"]

    def test_merges_empty_results(self) -> None:
        merged = _merge_results(SyncResult(), SyncResult())
        assert merged.prs_found == 0
        assert merged.errors == []


class TestGitLabOnlySync(TestCase):
    def test_gitlab_token_syncs_gitlab(self) -> None:
        overlay = SyncOverlay(gitlab_token="gl-token")
        mock_client = _make_mock_client([_MR_WITHOUT_ISSUE])

        with _patch_overlay(overlay), patch("teatree.backends.gitlab.api.GitLabAPI", return_value=mock_client):
            result = sync_followup()

        assert result.prs_found == 1
        assert result.tickets_created == 1

    def test_a_github_project_board_alone_is_not_synced(self) -> None:
        overlay = SyncOverlay(github_token="gh-token", github_owner="org", github_project_number=1, gitlab_token="")

        with _patch_overlay(overlay):
            result = sync_followup()

        assert len(result.errors) == 1
        assert "No code host token" in result.errors[0]
        assert Ticket.objects.count() == 0

    def test_no_tokens_returns_error(self) -> None:
        overlay = SyncOverlay(github_token="", gitlab_token="")
        with _patch_overlay(overlay):
            result = sync_followup()

        assert len(result.errors) == 1
        assert "No code host token" in result.errors[0]


class TestSyncLeavesReviewRequestsToTheScanner(TestCase):
    _RETIRED_CACHE_KEY = "teatree_pending_reviews"

    def setUp(self) -> None:
        cache.delete(self._RETIRED_CACHE_KEY)

    def test_gitlab_sync_lists_no_review_requests_and_writes_no_cache(self) -> None:
        overlay = SyncOverlay()
        client = _make_mock_client([_MR_WITH_ISSUE])
        with (
            _patch_overlay(overlay),
            patch("teatree.backends.gitlab.api.GitLabAPI", return_value=client),
        ):
            result = GitLabSyncBackend().sync(overlay)

        assert result.tickets_created == 1
        client.list_open_mrs_as_reviewer.assert_not_called()
        assert cache.get(self._RETIRED_CACHE_KEY) is None
