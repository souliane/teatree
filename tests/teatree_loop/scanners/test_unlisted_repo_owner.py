import logging

import pytest

from teatree.config.repos_row import RepoAction, allows
from teatree.loop.scanners.repository_scope import review_url_admitted, warn_skipped
from tests._declared_repos import declare, entry

PROJECT = "group/svc"
PREFIX = "https://gitlab.com/group/"
URL = f"https://gitlab.com/{PROJECT}/-/merge_requests/4"


def test_a_namespace_claim_does_not_grant_review_permission(caplog: pytest.LogCaptureFixture) -> None:
    refused = f"https://gitlab.com/{PROJECT}/-/merge_requests/41"
    warn_skipped.cache_clear()

    assert allows(PROJECT, RepoAction.READ, forge="gitlab")
    with caplog.at_level(logging.WARNING, logger="teatree.loop.scanners.repository_scope"):
        assert not review_url_admitted(refused, (PREFIX,), ())
        assert not review_url_admitted(refused, (PREFIX,), ())

    reason = f"review is refused on {PROJECT} (gitlab): add or update its repos.repositories row with the review action"
    assert [record.getMessage() for record in caplog.records] == [f"review scan: skipping {refused}, {reason}"]


def test_a_tracker_route_does_not_grant_repository_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, trackers={"tracker": {"project_path": "group/tracker", "routes": {}}})

    assert allows("Group/Bugs", RepoAction.READ, forge="gitlab")
    assert not allows("Group/Bugs", RepoAction.WRITE_ISSUE, forge="gitlab")


def test_a_repository_grant_admits_reviews_in_the_claimed_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("service", PROJECT, actions=["read", "review"])])

    assert review_url_admitted(URL, (PREFIX,), ())
