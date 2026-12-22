from teatree.core.intake.forge_payload import web_url_of
from teatree.core.models import PullRequest
from teatree.core.models.incoming_event import IncomingEvent
from teatree.source_activity.actors import ForgeActors
from teatree.ticket_intake.factory_instance import owns
from teatree.types import RawAPIDict
from teatree.utils.forge import FORGES

CONTENT_EVENT_NAMES = frozenset({"note", "issue_comment", "pull_request_review", "pull_request_review_comment"})
_ITEM_EVENT_NAMES = frozenset({"merge_request", "issue", "work_item"})


def admits_incoming_event(event: IncomingEvent) -> bool:
    """Whether the loop acts on *event*: only on this box's forge items, and on a comment only from a person."""
    if event.source not in FORGES:
        return True
    payload = event.payload_json or {}
    item = _forge_item(payload)
    if item is not None and not _ours(item):
        return False
    if _event_name(event) not in CONTENT_EVENT_NAMES:
        return True
    url = _project_url(payload) or (_item_url(item) if item is not None else "")
    return not ForgeActors.for_url(url).is_automation(event.actor)


def _forge_item(payload: RawAPIDict) -> RawAPIDict | None:
    if payload.get("object_kind") in _ITEM_EVENT_NAMES:
        return payload
    return next(
        (item for key in ("merge_request", "pull_request", "issue") if isinstance(item := payload.get(key), dict)), None
    )


def _ours(item: RawAPIDict) -> bool:
    if isinstance(item.get("labels"), list):
        return owns(item)
    return bool(url := _item_url(item)) and PullRequest.objects.filter(url=url).exists()


def _item_url(item: RawAPIDict) -> str:
    return web_url_of(item)


def _event_name(event: IncomingEvent) -> str:
    return event.event_name or str((event.payload_json or {}).get("object_kind") or "")


def _project_url(payload: RawAPIDict) -> str:
    project = payload.get("project") or payload.get("repository")
    return web_url_of(project) if isinstance(project, dict) else ""
