"""A replayed GitHub change names an actor only where the listing says who acted; any other change names none."""

import pytest

from teatree.core.models import IncomingEvent
from teatree.core.views import _github_poll_payload as replayed
from teatree.core.views._github_record import github_ingestion_record
from teatree.types import RawAPIDict
from tests import _github_deliveries as deliveries

_REPOSITORY = {"id": deliveries.REPO_ID, "full_name": deliveries.REPO, "default_branch": "main"}
_AUTHOR = {"login": "example-author", "type": "User"}
_OPENED = {"number": 7, "state": "open", "created_at": deliveries.WHEN, "updated_at": deliveries.WHEN, "user": _AUTHOR}
_EDITED = {**_OPENED, "updated_at": "2026-12-01T11:00:00Z"}
_CLOSED = {**_EDITED, "state": "closed", "merged_at": "2026-12-01T11:00:00Z"}
_REVIEW = {"id": 900010, "state": "APPROVED", "submitted_at": deliveries.WHEN, "user": {"login": "example-reviewer"}}
_SUITE = {"id": 900020, "status": "completed", "updated_at": deliveries.WHEN}
_COMMIT = {"sha": deliveries.HEAD, "commit": {"message": "Change it", "committer": {"date": deliveries.WHEN}}}


@pytest.mark.parametrize(
    ("event", "payload", "actor"),
    [
        ("pull_request", replayed.pull_request_payload(_REPOSITORY, _OPENED), "example-author"),
        ("pull_request", replayed.pull_request_payload(_REPOSITORY, _EDITED), ""),
        ("pull_request", replayed.pull_request_payload(_REPOSITORY, _CLOSED), ""),
        ("pull_request_review", replayed.review_payload(_REPOSITORY, _OPENED, _REVIEW), "example-reviewer"),
        ("check_suite", replayed.check_suite_payload(_REPOSITORY, _SUITE), ""),
        ("push", replayed.push_payload(_REPOSITORY, branch="main", commit=_COMMIT), ""),
        ("issues", replayed.issue_payload(_REPOSITORY, {**_OPENED, "number": 11}), "example-author"),
        ("issues", replayed.issue_payload(_REPOSITORY, {**_EDITED, "number": 11}), ""),
    ],
    ids=[
        "opened-by-its-author",
        "edited",
        "closed",
        "review-by-its-reviewer",
        "check-suite",
        "push",
        "issue-opened-by-its-author",
        "issue-edited",
    ],
)
def test_a_replayed_change_names_an_actor_only_where_the_listing_names_one(
    event: str, payload: RawAPIDict, actor: str
) -> None:
    record = github_ingestion_record(
        event=event, payload=payload, delivery="", signer="", origin=IncomingEvent.Origin.POLL
    )

    assert record.actor == actor
