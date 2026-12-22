"""``github_ingestion_record``: one GitHub delivery as the row the ingest path stores, read from invented payloads."""

from datetime import UTC, datetime

import pytest

from teatree.core.models import IncomingEvent
from teatree.core.views._github_record import NO_TIME, change_key, github_ingestion_record
from teatree.types import RawAPIDict
from tests import _github_deliveries as deliveries

_REPO_KEY = f"github:{deliveries.REPO_ID}"
_WHEN = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
_SECONDS = int(_WHEN.timestamp())
_CHANGE = f"github:{deliveries.REPO_ID}"


@pytest.mark.parametrize(
    ("event", "payload", "expected"),
    [
        (
            "pull_request",
            deliveries.pull_request("synchronize"),
            ("synchronize", _REPO_KEY, "7", f"{_CHANGE}:pull_request:7:update:{_SECONDS}", _WHEN),
        ),
        (
            "pull_request_review",
            deliveries.review(),
            ("submitted", _REPO_KEY, "7", f"github:review:{deliveries.REPO_ID}#7:900010", _WHEN),
        ),
        (
            "issues",
            deliveries.issue("edited"),
            ("edited", _REPO_KEY, "11", f"{_CHANGE}:issues:11:update:{_SECONDS}", _WHEN),
        ),
        (
            "check_suite",
            deliveries.check_suite(),
            ("completed", _REPO_KEY, "900020", f"{_CHANGE}:check_suite:900020:success:{_SECONDS}", _WHEN),
        ),
        (
            "push",
            deliveries.push(),
            ("", _REPO_KEY, "refs/heads/main", f"{_CHANGE}:push:refs/heads/main:{deliveries.HEAD}", _WHEN),
        ),
        (
            "push",
            deliveries.push(deleted=True),
            (
                "",
                _REPO_KEY,
                "refs/heads/main",
                f"{_CHANGE}:push:refs/heads/main:{deliveries.HEAD}",
                datetime.fromtimestamp(1_796_000_000, tz=UTC),
            ),
        ),
        ("installation", deliveries.installation("suspend"), ("suspend", "", "", "github:d-1", None)),
    ],
    ids=["pull-request", "review-shared-with-its-poll", "issue", "check-suite", "push", "branch-deleting-push", "app"],
)
def test_a_delivery_names_its_action_repository_subject_key_and_time(
    event: str, payload: RawAPIDict, expected: tuple[str, str, str, str, datetime | None]
) -> None:
    record = github_ingestion_record(
        event=event, payload=payload, delivery="d-1", signer="repository-1", origin=IncomingEvent.Origin.WEBHOOK
    )

    assert (record.action, record.repo_key, record.thread_ref, record.idempotency_key, record.occurred_at) == expected
    assert (record.source, record.event_name, record.dead_letter_reason) == (IncomingEvent.Source.GITHUB, event, "")


def test_an_event_that_carries_its_time_and_arrives_without_it_is_stored_unhandled() -> None:
    payload = deliveries.pull_request()
    payload["pull_request"] = {**payload["pull_request"], "updated_at": "not a time"}

    record = github_ingestion_record(
        event="pull_request", payload=payload, delivery="d-1", signer="", origin=IncomingEvent.Origin.WEBHOOK
    )

    assert (record.occurred_at, record.dead_letter_reason) == (None, NO_TIME)


def test_an_unexpected_shape_yields_empty_fields_not_an_exception() -> None:
    payload: RawAPIDict = {"action": 3, "repository": {"id": True, "full_name": 9}, "pull_request": []}

    record = github_ingestion_record(
        event="pull_request", payload=payload, delivery="d-1", signer="", origin=IncomingEvent.Origin.WEBHOOK
    )

    assert (record.action, record.repo_key, record.channel_ref, record.thread_ref) == ("", "", "", "")


@pytest.mark.parametrize(
    ("delivered", "replayed"),
    [
        ("synchronize", "edited"),
        ("edited", "edited"),
        ("opened", "opened"),
        ("closed", "closed"),
    ],
    ids=["push-to-the-branch", "edit", "open", "close"],
)
def test_a_pull_request_change_and_its_replay_share_one_key(delivered: str, replayed: str) -> None:
    assert change_key("pull_request", delivered, deliveries.pull_request(delivered)) == change_key(
        "pull_request", replayed, deliveries.pull_request(replayed)
    )


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("pull_request", deliveries.pull_request("labeled")),
        ("pull_request", deliveries.pull_request("reopened")),
        ("issues", deliveries.issue("reopened")),
        ("issue_comment", deliveries.comment()),
        ("installation", deliveries.installation("created")),
    ],
    ids=["label", "reopen", "issue-reopen", "comment", "app"],
)
def test_a_change_a_replay_cannot_rebuild_keeps_its_delivery_s_key(event: str, payload: RawAPIDict) -> None:
    record = github_ingestion_record(
        event=event, payload=payload, delivery="d-9", signer="", origin=IncomingEvent.Origin.WEBHOOK
    )

    assert (change_key(event, str(payload.get("action", "")), payload), record.idempotency_key) == ("", "github:d-9")


def test_a_replayed_change_that_names_no_change_is_refused_not_stored_under_an_empty_key() -> None:
    with pytest.raises(ValueError, match="needs a delivery id"):
        github_ingestion_record(
            event="issue_comment",
            payload=deliveries.comment(),
            delivery="",
            signer="",
            origin=IncomingEvent.Origin.POLL,
        )
