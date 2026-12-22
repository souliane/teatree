"""``gitlab_ingestion_record``: the one builder of a GitLab delivery, for the HTTP receiver and the relay pull."""

from datetime import UTC, datetime
from typing import Any

import pytest

from teatree.core.models import IncomingEvent
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._gitlab_subject import GitLabMergeRequestRef, merge_request_ref

_PROJECT = {"id": 101, "path_with_namespace": "group/project"}
_MOMENT = datetime(2026, 11, 17, 8, 0, tzinfo=UTC)


def _record(payload: dict[str, Any], *, header: str = "", origin: str = IncomingEvent.Origin.WEBHOOK):
    return gitlab_ingestion_record(payload, delivery_id="d-1", event_header=header, origin=origin, occurred_at=_MOMENT)


def test_a_merge_request_delivery_names_its_project_merge_request_and_action() -> None:
    record = _record(
        {
            "object_kind": "merge_request",
            "user": {"username": "alice"},
            "project": _PROJECT,
            "object_attributes": {"iid": 7, "action": "approved"},
        }
    )

    assert (record.source, record.idempotency_key, record.event_name, record.action) == (
        IncomingEvent.Source.GITLAB,
        "gitlab:d-1",
        "merge_request",
        "approved",
    )
    assert (record.actor, record.channel_ref, record.thread_ref, record.repo_key) == (
        "alice",
        "group/project",
        "7",
        "gitlab:101",
    )
    assert (record.origin, record.occurred_at, record.settled) == (IncomingEvent.Origin.WEBHOOK, _MOMENT, True)


def test_a_pipeline_has_no_action_so_its_status_is_the_action_and_its_merge_request_the_thread() -> None:
    record = _record(
        {
            "object_kind": "pipeline",
            "project": _PROJECT,
            "object_attributes": {"id": 900, "iid": 55, "status": "failed", "sha": "h3"},
            "merge_request": {"iid": 9},
        }
    )

    assert (record.event_name, record.action, record.thread_ref) == ("pipeline", "failed", "9")


def test_a_pipeline_without_a_merge_request_names_no_thread() -> None:
    record = _record(
        {
            "object_kind": "pipeline",
            "project": _PROJECT,
            "object_attributes": {"id": 900, "iid": 55, "status": "success"},
        }
    )

    assert record.thread_ref == ""


def test_a_delivery_without_object_kind_takes_its_name_from_the_event_header() -> None:
    assert _record({}, header="Merge Request Hook").event_name == "merge_request"


def test_an_empty_delivery_is_an_identity_row_with_nothing_to_keep() -> None:
    record = _record({}, header="Note Hook", origin=IncomingEvent.Origin.RELAY)

    assert (
        record.event_name,
        record.action,
        record.channel_ref,
        record.thread_ref,
        record.body,
        record.payload_json,
    ) == (
        "note",
        "",
        "",
        "",
        "",
        {},
    )


@pytest.mark.parametrize(
    ("payload", "ref"),
    [
        (
            {
                "object_kind": "merge_request",
                "project": _PROJECT,
                "object_attributes": {"iid": 7, "last_commit": {"id": "h1"}},
            },
            GitLabMergeRequestRef("group/project", 7, "h1"),
        ),
        (
            {
                "object_kind": "note",
                "project": _PROJECT,
                "object_attributes": {"id": 9},
                "merge_request": {"iid": 8, "last_commit": {"id": "h2"}},
            },
            GitLabMergeRequestRef("group/project", 8, "h2"),
        ),
        (
            {
                "object_kind": "pipeline",
                "project": _PROJECT,
                "object_attributes": {"iid": 55, "sha": "h3"},
                "merge_request": {"iid": 9},
            },
            GitLabMergeRequestRef("group/project", 9, "h3"),
        ),
        ({"object_kind": "pipeline", "project": _PROJECT, "object_attributes": {"iid": 55, "sha": "h3"}}, None),
        ({"object_kind": "issue", "project": _PROJECT, "object_attributes": {"iid": 3}}, None),
        ({"object_kind": "merge_request", "object_attributes": {"iid": 7}}, None),
    ],
)
def test_the_merge_request_an_event_is_about(payload: dict[str, Any], ref: GitLabMergeRequestRef | None) -> None:
    assert merge_request_ref(payload) == ref


def _merge_request_change(updated_at: str, *, action: str = "update", user: str = "alice") -> dict[str, Any]:
    return {
        "object_kind": "merge_request",
        "user": {"username": user},
        "project": _PROJECT,
        "object_attributes": {"iid": 7, "action": action, "updated_at": updated_at, "last_commit": {"id": "h1"}},
    }


def _keyed(payload: dict[str, Any], delivery_id: str, origin: str = IncomingEvent.Origin.WEBHOOK) -> str:
    return gitlab_ingestion_record(
        payload, delivery_id=delivery_id, event_header="", origin=origin, occurred_at=None
    ).idempotency_key


def test_two_deliveries_of_one_merge_request_change_share_its_key_whatever_the_time_format() -> None:
    webhook = _keyed(_merge_request_change("2026-11-23 10:00:00 UTC"), "d-1")
    polled = _keyed(_merge_request_change("2026-11-23T10:00:00.000Z"), "", IncomingEvent.Origin.POLL)

    assert webhook == polled == "gitlab:101:merge_request:7:update:1795428000:h1"


def test_a_later_change_of_the_same_merge_request_gets_a_new_key() -> None:
    assert _keyed(_merge_request_change("2026-11-23 10:00:00 UTC"), "d-1") != _keyed(
        _merge_request_change("2026-11-23 10:05:00 UTC"), "d-1"
    )


def test_two_approvals_at_one_head_are_two_changes() -> None:
    alice = _keyed(_merge_request_change("2026-11-23 10:00:00 UTC", action="approved"), "d-1")
    bob = _keyed(_merge_request_change("2026-11-23 10:00:00 UTC", action="approved", user="bob"), "d-2")

    assert alice != bob


def _pipeline(status: str) -> dict[str, Any]:
    return {"object_kind": "pipeline", "project": _PROJECT, "object_attributes": {"id": 900, "status": status}}


def _note(action: str, updated_at: str) -> dict[str, Any]:
    attributes = {"id": 50, "action": action, "updated_at": updated_at}
    return {"object_kind": "note", "project": _PROJECT, "object_attributes": attributes}


def test_each_status_a_pipeline_moves_through_is_its_own_change() -> None:
    keys = [_keyed(_pipeline(status), f"d-{status}") for status in ("running", "failed", "success")]

    assert keys == [
        "gitlab:101:pipeline:900:running",
        "gitlab:101:pipeline:900:failed",
        "gitlab:101:pipeline:900:success",
    ]


def test_a_note_edited_later_is_a_new_change_and_a_resend_is_not() -> None:
    created = _keyed(_note("create", "2026-11-23 10:00:00 UTC"), "d-1")
    resent = _keyed(_note("create", "2026-11-23 10:00:00 UTC"), "d-2")
    edited = _keyed(_note("update", "2026-11-23 10:07:00 UTC"), "d-3")

    assert created == resent == "gitlab:101:note:50:1795428000:create"
    assert edited not in {created, resent}


def test_a_change_with_no_identity_keeps_its_delivery_key_and_cannot_be_polled() -> None:
    push = {"object_kind": "push", "project": _PROJECT, "after": "h1"}

    assert _keyed(push, "d-1") == "gitlab:d-1"
    with pytest.raises(ValueError, match="no change identity"):
        _keyed(push, "", IncomingEvent.Origin.POLL)


def test_an_issue_change_is_keyed_by_its_iid_action_and_time() -> None:
    attributes = {"iid": 3, "action": "open", "updated_at": "2026-11-23 10:00:00 UTC"}
    issue = {"object_kind": "issue", "project": _PROJECT, "object_attributes": attributes}

    assert _keyed(issue, "d-1") == "gitlab:101:issue:3:open:1795428000"


def _untimed(payload: dict[str, Any]):
    return gitlab_ingestion_record(
        payload, delivery_id="d-1", event_header="", origin=IncomingEvent.Origin.WEBHOOK, occurred_at=None
    )


def test_a_delivered_push_names_its_author_from_the_field_gitlab_puts_beside_the_payload() -> None:
    push = {"object_kind": "push", "user_username": "alice", "project": _PROJECT, "ref": "refs/heads/main"}

    assert _untimed({**push, "after": "a" * 40}).actor == "alice"


@pytest.mark.parametrize("kind", ["merge_request", "note", "issue"])
@pytest.mark.parametrize("stamp", ["2026-11-17 08:00:00 UTC", "2026-11-17T08:00:00.000Z", "2026-11-17T09:00:00+01:00"])
def test_a_delivery_with_no_given_time_takes_the_time_its_payload_says_the_change_happened(
    kind: str, stamp: str
) -> None:
    attributes = {"id": 5, "iid": 7, "action": "update", "updated_at": stamp}

    assert _untimed({"object_kind": kind, "project": _PROJECT, "object_attributes": attributes}).occurred_at == _MOMENT


@pytest.mark.parametrize(
    "payload",
    [
        {"object_kind": "merge_request", "object_attributes": {"iid": 7, "updated_at": "yesterday"}},
        {"object_kind": "merge_request", "object_attributes": {"iid": 7, "updated_at": "2026-11-17 08:00:00"}},
        {"object_kind": "merge_request", "object_attributes": {"iid": 7}},
        {"object_kind": "merge_request", "object_attributes": "none"},
        {"object_kind": "push", "ref": "refs/heads/main", "after": "a" * 40},
        {"object_kind": "pipeline", "object_attributes": {"id": 9, "status": "failed", "updated_at": "2026-11-17"}},
    ],
)
def test_a_payload_that_states_no_readable_time_leaves_the_time_unknown(payload: dict[str, Any]) -> None:
    assert _untimed({**payload, "project": _PROJECT}).occurred_at is None


def test_a_time_the_caller_gives_is_kept_over_the_payloads_own() -> None:
    attributes = {"iid": 7, "action": "update", "updated_at": "2026-11-18 08:00:00 UTC"}

    record = _record({"object_kind": "merge_request", "project": _PROJECT, "object_attributes": attributes})

    assert record.occurred_at == _MOMENT
