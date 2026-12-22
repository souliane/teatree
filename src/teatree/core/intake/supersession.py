from datetime import datetime

from teatree.core.models import IncomingEvent

#: Per forge and event, the object and the field that order two events of one subject.
_VERSION_PATHS = {
    IncomingEvent.Source.GITLAB: {
        "pipeline": ("object_attributes", "id"),
        "note": ("object_attributes", "id"),
        "merge_request": ("object_attributes", "updated_at"),
    },
    IncomingEvent.Source.GITHUB: {
        "check_suite": ("check_suite", "id"),
        "issue_comment": ("comment", "id"),
        "pull_request": ("pull_request", "updated_at"),
    },
}


def _version(event: IncomingEvent) -> float | None:
    path = _VERSION_PATHS.get(event.source, {}).get(event.event_name)
    subject = (event.payload_json or {}).get(path[0]) if path else None
    return forge_version(subject.get(path[1]) if path and isinstance(subject, dict) else None)


def forge_version(value: object) -> float | None:
    """A forge id or timestamp as one comparable number, None when it is neither."""
    if type(value) is int:
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace(" UTC", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def whole_seconds(timestamp: str) -> str:
    """A forge time in whole seconds: a webhook carries whole seconds and an API listing may carry milliseconds."""
    version = forge_version(timestamp)
    return "" if version is None else str(int(version))


def stale_reason(event: IncomingEvent) -> str | None:
    """Why a newer event of the same subject is waiting, or None when *event* is to be handled.

    The subject's own version decides (pipeline, suite or comment id, request ``updated_at``), never arrival order;
    a tie, a missing version or a subject with no newer pending event is handled.
    """
    mine = _version(event)
    if mine is None or not event.thread_ref:
        return None
    others = (
        IncomingEvent.objects.unsettled()
        .filter(
            source=event.source,
            channel_ref=event.channel_ref,
            thread_ref=event.thread_ref,
            event_name=event.event_name,
        )
        .exclude(pk=event.pk)
    )
    newer = next((other.pk for other in others if (version := _version(other)) is not None and version > mine), None)
    return None if newer is None else f"incoming event {newer} of the same subject is newer"
