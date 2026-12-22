from datetime import UTC, datetime

from teatree.core.intake.supersession import whole_seconds
from teatree.core.models import IncomingEvent
from teatree.core.views._gitlab_subject import merge_request_ref, payload_text
from teatree.core.views._webhook_persistence import IngestionRecord
from teatree.types import RawAPIDict

_NAME_LIMIT = 64
_APPROVAL_ACTIONS = frozenset({"approved", "unapproved", "approval", "unapproval"})
#: The kinds whose payload says when the change happened; a push and a pipeline status carry no such time.
_TIMED_KINDS = frozenset({"merge_request", "note", "issue"})


def _actor(payload: RawAPIDict) -> str:
    """Who caused the event: a push names its author beside the payload, every other kind inside ``user``."""
    return payload_text(payload, "user", "username") or payload_text(payload, "user_username")


def changed_at(payload: RawAPIDict) -> datetime | None:
    """When the payload says its change happened; ``None`` for a kind that carries no time or an unreadable one."""
    if payload.get("object_kind") not in _TIMED_KINDS:
        return None
    try:
        stated = datetime.fromisoformat(
            payload_text(payload, "object_attributes", "updated_at").replace(" UTC", "+00:00")
        )
    except ValueError:
        return None
    # A time with no zone could be any instant, so it is not taken as the event's.
    return stated.astimezone(UTC) if stated.tzinfo else None


def _event_name(payload: RawAPIDict, event_header: str) -> str:
    kind = payload.get("object_kind")
    name = kind if isinstance(kind, str) and kind else event_header.removesuffix(" Hook").lower().replace(" ", "_")
    return name[:_NAME_LIMIT]


def _repo_key(payload: RawAPIDict) -> str:
    project = payload.get("project")
    project_id = project.get("id") if isinstance(project, dict) else None
    return f"gitlab:{project_id}" if type(project_id) is int and 0 < project_id <= 2**63 - 1 else ""


def _action(payload: RawAPIDict) -> str:
    """A pipeline or a job has no action: its status is the one a handler is registered for."""
    if payload.get("object_kind") == "build":
        return payload_text(payload, "build_status")[:_NAME_LIMIT]
    attribute = "status" if payload.get("object_kind") == "pipeline" else "action"
    return payload_text(payload, "object_attributes", attribute)[:_NAME_LIMIT]


def _thread_ref(payload: RawAPIDict) -> str:
    if (ref := merge_request_ref(payload)) is not None:
        return str(ref.iid)
    return "" if payload.get("object_kind") == "pipeline" else payload_text(payload, "object_attributes", "iid")


def _change_identity(payload: RawAPIDict) -> tuple[str, ...]:
    """What tells this change from every other change of its subject; empty when the payload does not say."""
    kind = payload.get("object_kind")
    if kind == "merge_request":
        action = _action(payload)
        required = (
            payload_text(payload, "object_attributes", "iid"),
            action,
            whole_seconds(payload_text(payload, "object_attributes", "updated_at")),
        )
        approver = payload_text(payload, "user", "username") if action in _APPROVAL_ACTIONS else ""
        optional = (payload_text(payload, "object_attributes", "last_commit", "id"), approver)
    elif kind == "pipeline":
        required, optional = (payload_text(payload, "object_attributes", "id"), _action(payload)), ()
    elif kind == "build":
        required, optional = (payload_text(payload, "build_id"), _action(payload)), ()
    elif kind == "note":
        updated = whole_seconds(payload_text(payload, "object_attributes", "updated_at"))
        required, optional = (payload_text(payload, "object_attributes", "id"), updated), (_action(payload),)
    elif kind == "issue":
        updated = whole_seconds(payload_text(payload, "object_attributes", "updated_at"))
        required, optional = (payload_text(payload, "object_attributes", "iid"), _action(payload), updated), ()
    else:
        return ()
    return (*required, *filter(None, optional)) if all(required) else ()


def change_key(payload: RawAPIDict) -> str:
    """The idempotency key of the change a payload reports, the same for its webhook and its poll; empty if unknown."""
    repo_key, identity = _repo_key(payload), _change_identity(payload)
    return ":".join((repo_key, str(payload["object_kind"]), *identity)) if repo_key and identity else ""


def _idempotency_key(payload: RawAPIDict, delivery_id: str) -> str:
    if key := change_key(payload):
        return key
    if not delivery_id:
        msg = f"a GitLab {payload.get('object_kind') or 'event'} with no change identity needs a delivery id"
        raise ValueError(msg)
    return f"gitlab:{delivery_id}"


def gitlab_ingestion_record(
    payload: RawAPIDict, *, delivery_id: str, event_header: str, origin: str, occurred_at: datetime | None
) -> IngestionRecord:
    return IngestionRecord(
        source=IncomingEvent.Source.GITLAB,
        idempotency_key=_idempotency_key(payload, delivery_id),
        event_name=_event_name(payload, event_header),
        origin=origin,
        repo_key=_repo_key(payload),
        action=_action(payload),
        occurred_at=occurred_at or changed_at(payload),
        actor=_actor(payload),
        channel_ref=payload_text(payload, "project", "path_with_namespace"),
        thread_ref=_thread_ref(payload),
        body=payload_text(payload, "object_kind"),
        payload_json=payload,
        settled=True,
    )
