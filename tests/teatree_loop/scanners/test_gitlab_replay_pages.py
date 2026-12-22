"""Issue replay keeps its window until every GitLab page is readable."""

from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.models import IncomingEvent, ReplayCursor
from teatree.loop.scanners.base import ScannerError
from teatree.loop.scanners.gitlab_replay import GitLabIssueReplayScanner
from tests.teatree_loop.scanners.test_gitlab_replay import NOW, OPENED_ISSUE, PROJECT


class TestIncompleteIssueListing(TestCase):
    def test_a_non_list_second_page_preserves_the_window(self) -> None:
        self.check_recovery(next_page="2", second_page={"message": "unavailable"})

    def test_a_continuation_that_skips_page_two_preserves_the_window(self) -> None:
        self.check_recovery(next_page="3", second_page=[])

    def check_recovery(self, *, next_page: str, second_page: object) -> None:
        scanner = GitLabIssueReplayScanner(
            projects=lambda: {PROJECT: None}, api=GitLabAPI(token="fixture", base_url="https://forge.example/api/v4")
        )
        ReplayCursor.objects.advance(project=PROJECT, family=ReplayCursor.ISSUES, to=NOW)
        healthy = False

        def get(url: str, **_kwargs: object) -> httpx.Response:
            request = httpx.Request("GET", url)
            headers = {}
            if not request.url.path.endswith("/issues"):
                body = {"id": 101, "path_with_namespace": PROJECT, "path": "project"}
            elif request.url.params["page"] == "1":
                body = [OPENED_ISSUE]
                headers["x-next-page"] = "2" if healthy else next_page
            else:
                body = [{**OPENED_ISSUE, "iid": 483}] if healthy else second_page
            return httpx.Response(200, json=body, headers=headers, request=request)

        with (
            patch("httpx.Client.get", side_effect=get),
            patch("django.utils.timezone.now", return_value=NOW + timedelta(hours=1)),
        ):
            with pytest.raises(ScannerError):
                scanner.scan()
            assert ReplayCursor.objects.read_until(project=PROJECT, family=ReplayCursor.ISSUES) == NOW
            healthy = True
            recovered = scanner.replay_project(PROJECT)
            retried = scanner.replay_project(PROJECT)
        assert recovered.new == retried.duplicate == 2
        assert set(IncomingEvent.objects.values_list("thread_ref", flat=True)) == {"482", "483"}
        assert ReplayCursor.objects.get().read_until > NOW
