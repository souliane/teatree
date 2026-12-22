"""A pull request owed an unasked review is stored as the change its delivery reports, for review intake to mint.

The record builder and ``ingest`` run for real; only the forge's repository read is faked.
"""

from typing import cast

from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import IncomingEvent
from teatree.loop.scanners.review_intake_offer import offered_to_intake
from teatree.types import RawAPIDict
from tests import _github_deliveries as deliveries

REPO = deliveries.REPO
SEARCHED_PULL: RawAPIDict = {
    "number": 7,
    "state": "open",
    "title": "Add the example feature",
    "html_url": f"https://github.com/{REPO}/pull/7",
    "created_at": "2026-12-01T09:00:00Z",
    "updated_at": deliveries.WHEN,
    "user": {"login": "example-person", "type": "User"},
    "draft": False,
}


class FakeHost:
    def __init__(self, repository: RawAPIDict) -> None:
        self.repository = repository

    def get_repo(self, *, repo: str) -> RawAPIDict:
        return self.repository if repo == REPO else {"error": f"Could not resolve repo: {repo}"}


def _host(repository: RawAPIDict) -> CodeHostBackend:
    return cast("CodeHostBackend", FakeHost(repository))


class TestAGitHubPullRequestIsOffered(TestCase):
    def test_each_pass_stores_one_polled_change_naming_no_actor(self) -> None:
        host = _host({"id": deliveries.REPO_ID, "full_name": REPO, "html_url": f"https://github.com/{REPO}"})

        offered = [offered_to_intake(host, SEARCHED_PULL, at) for at in ("pass-one", "pass-two")]

        rows = IncomingEvent.objects.order_by("pk")
        assert offered == [True, True]
        assert [(row.source, row.event_name, row.action, row.origin, row.actor) for row in rows] == [
            ("github", "pull_request", "edited", IncomingEvent.Origin.POLL, "")
        ] * 2
        assert [row.idempotency_key.rpartition(":offered:")[2] for row in rows] == ["pass-one", "pass-two"]

    def test_a_repository_that_cannot_be_read_offers_nothing(self) -> None:
        assert offered_to_intake(_host({"error": "Repo not found"}), SEARCHED_PULL, "pass-one") is False
        assert not IncomingEvent.objects.exists()
