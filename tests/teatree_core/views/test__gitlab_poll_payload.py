"""A change read through the GitLab REST API maps to the payload its webhook delivers, so both build one record."""

from datetime import UTC, datetime

from teatree.core.models import IncomingEvent
from teatree.core.views._gitlab_poll_payload import issue_payload, merge_request_payload, note_payload, pipeline_payload
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord
from teatree.types import RawAPIDict

PROJECT: RawAPIDict = {"id": 101, "path_with_namespace": "group/project", "name": "project"}
HEAD = "a" * 40
_SAME = ("idempotency_key", "event_name", "action", "repo_key", "channel_ref", "thread_ref")


def _webhook(payload: RawAPIDict) -> IngestionRecord:
    return gitlab_ingestion_record(
        payload, delivery_id="d-1", event_header="", origin=IncomingEvent.Origin.WEBHOOK, occurred_at=None
    )


def _polled(payload: RawAPIDict) -> IngestionRecord:
    return gitlab_ingestion_record(
        payload, delivery_id="", event_header="", origin=IncomingEvent.Origin.POLL, occurred_at=datetime.now(UTC)
    )


def _fields(record: IngestionRecord) -> tuple[object, ...]:
    return tuple(getattr(record, name) for name in _SAME)


def _project_ref() -> RawAPIDict:
    return {"id": 101, "path_with_namespace": "group/project"}


def test_a_polled_merge_request_change_is_the_record_its_webhook_builds() -> None:
    rest = {"iid": 7, "state": "opened", "sha": HEAD, "updated_at": "2026-11-23T10:00:00.000Z", "title": "Fix"}
    webhook = {
        "object_kind": "merge_request",
        "user": {"username": "alice"},
        "project": _project_ref(),
        "object_attributes": {
            "iid": 7,
            "action": "update",
            "state": "opened",
            "updated_at": "2026-11-23 10:00:00 UTC",
            "last_commit": {"id": HEAD},
        },
    }

    assert _fields(_polled(merge_request_payload(PROJECT, rest, action="update"))) == _fields(_webhook(webhook))


def test_a_polled_approval_names_its_approver_as_the_webhook_does() -> None:
    rest = {"iid": 7, "sha": HEAD, "updated_at": "2026-11-23T10:00:00Z"}
    webhook = {
        "object_kind": "merge_request",
        "user": {"username": "bob"},
        "project": _project_ref(),
        "object_attributes": {
            "iid": 7,
            "action": "approved",
            "updated_at": "2026-11-23 10:00:00 UTC",
            "last_commit": {"id": HEAD},
        },
    }

    polled = _polled(merge_request_payload(PROJECT, rest, action="approved", actor="bob"))

    assert _fields(polled) == _fields(_webhook(webhook))
    assert polled.actor == "bob"


def test_a_polled_pipeline_is_the_record_its_webhook_builds() -> None:
    rest = {"id": 900, "sha": HEAD, "status": "failed", "ref": "feature", "updated_at": "2026-11-23T10:00:00Z"}
    webhook = {
        "object_kind": "pipeline",
        "project": _project_ref(),
        "object_attributes": {"id": 900, "sha": HEAD, "status": "failed", "ref": "feature"},
        "merge_request": {"iid": 7},
    }

    assert _fields(_polled(pipeline_payload(PROJECT, rest, merge_request={"iid": 7}))) == _fields(_webhook(webhook))


def test_a_polled_pipeline_of_no_merge_request_names_no_thread() -> None:
    rest = {"id": 900, "sha": HEAD, "status": "success"}

    assert _polled(pipeline_payload(PROJECT, rest, merge_request=None)).thread_ref == ""


def test_a_polled_note_is_the_record_its_webhook_builds() -> None:
    moment = "2026-11-23T10:00:00.000Z"
    rest = {
        "id": 50,
        "body": "please fix",
        "author": {"username": "carol"},
        "noteable_type": "MergeRequest",
        "created_at": moment,
        "updated_at": moment,
    }
    attributes = {"id": 50, "note": "please fix", "action": "create", "updated_at": "2026-11-23 10:00:00 UTC"}
    webhook = {
        "object_kind": "note",
        "user": {"username": "carol"},
        "project": _project_ref(),
        "object_attributes": attributes,
        "merge_request": {"iid": 7},
    }

    polled = _polled(note_payload(PROJECT, rest, merge_request={"iid": 7}))

    assert _fields(polled) == _fields(_webhook(webhook))
    assert polled.actor == "carol"


def test_a_polled_note_edited_after_it_was_written_is_the_record_of_its_edit() -> None:
    rest = {"id": 50, "created_at": "2026-11-23T10:00:00Z", "updated_at": "2026-11-23T10:07:00Z"}
    attributes = {"id": 50, "action": "update", "updated_at": "2026-11-23 10:07:00 UTC"}
    webhook = {
        "object_kind": "note",
        "project": _project_ref(),
        "object_attributes": attributes,
        "merge_request": {"iid": 7},
    }

    assert _fields(_polled(note_payload(PROJECT, rest, merge_request={"iid": 7}))) == _fields(_webhook(webhook))


def test_a_polled_merge_request_carries_its_labels_as_a_webhook_does_and_none_when_they_were_not_read() -> None:
    labelled = merge_request_payload(PROJECT, {"iid": 7, "labels": ["factory::box-a", "bug"]}, action="update")
    unread = merge_request_payload(PROJECT, {"iid": 7}, action="update")

    assert labelled["labels"] == [{"title": "factory::box-a"}, {"title": "bug"}]
    assert "labels" not in unread


def test_a_polled_issue_change_is_the_record_its_webhook_builds() -> None:
    rest = {
        "iid": 482,
        "state": "opened",
        "title": "Handle events",
        "description": "scope",
        "updated_at": "2026-11-23T10:00:00.000Z",
        "web_url": "https://gitlab.com/group/project/-/issues/482",
        "labels": ["bug"],
    }
    webhook = {
        "object_kind": "issue",
        "user": {"username": "alice"},
        "project": _project_ref(),
        "object_attributes": {"iid": 482, "action": "update", "updated_at": "2026-11-23 10:00:00 UTC"},
        "labels": [{"title": "bug"}],
    }

    polled = _polled(issue_payload(PROJECT, rest, action="update"))

    assert _fields(polled) == _fields(_webhook(webhook))
    assert polled.payload_json["object_attributes"]["description"] == "scope"
    assert polled.payload_json["labels"] == [{"title": "bug"}]
