"""One GitHub delivery as an ingestion record: total field reads, so an unexpected shape yields empty fields."""

from collections.abc import Mapping
from datetime import UTC, datetime

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from teatree.core.intake.forge_payload import login_of
from teatree.core.intake.github_events import REACTION_WORDS, TIMESTAMP_PATHS
from teatree.core.intake.supersession import whole_seconds
from teatree.core.models import IncomingEvent
from teatree.core.views._webhook_persistence import IngestionRecord
from teatree.types import RawAPIDict

_NAME_LIMIT = 64
_PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_review", "pull_request_review_comment"})
_EARLIEST_EVENT = datetime(1970, 1, 1, tzinfo=UTC)
_LATEST_EVENT = datetime(2100, 1, 1, tzinfo=UTC)
_MAX_ID = 2**63 - 1
NO_TIME = "a delivery of an event that carries its time, without one: it cannot be told from a late replay"


def part(data: RawAPIDict, key: str) -> RawAPIDict:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def text(data: RawAPIDict, key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def object_id(data: RawAPIDict, key: str) -> int | None:
    value = data.get(key)
    return value if type(value) is int and 0 < value <= _MAX_ID else None


def _number(data: RawAPIDict, key: str) -> str:
    return str(found) if (found := object_id(data, key)) else ""


def repo_key(payload: RawAPIDict) -> str:
    return f"github:{repo_id}" if (repo_id := object_id(part(payload, "repository"), "id")) else ""


def _review_identity(payload: RawAPIDict) -> str:
    number = _number(part(payload, "pull_request"), "number")
    review_id = _number(part(payload, "review"), "id")
    repo_id = object_id(part(payload, "repository"), "id")
    return f"github:review:{repo_id}#{number}:{review_id}" if repo_id and number and review_id else ""


#: Per event, the part that names its subject and the field that numbers it.
_CHANGE_SUBJECTS: Mapping[str, tuple[str, str]] = {
    "pull_request": ("pull_request", "number"),
    "issues": ("issue", "number"),
    "check_suite": ("check_suite", "id"),
}
#: The reaction words a replay can tell from the subject's own fields; any other action keeps its delivery's key.
_REPLAYABLE_WORDS = frozenset({"open", "update", "close", "success"})


def _change_identity(event: str, action: str, payload: RawAPIDict) -> str:
    if event == "push":
        ref, after = text(payload, "ref"), text(payload, "after")
        return f"{ref}:{after}" if ref and after else ""
    subject = _CHANGE_SUBJECTS.get(event)
    word = REACTION_WORDS.get((event, action), ("", ""))[1]
    if subject is None or word not in _REPLAYABLE_WORDS:
        return ""
    number = _number(part(payload, subject[0]), subject[1])
    holder, field = TIMESTAMP_PATHS[event]
    seconds = whole_seconds(text(part(payload, holder), field))
    return f"{number}:{word}:{seconds}" if number and seconds else ""


def change_key(event: str, action: str, payload: RawAPIDict) -> str:
    """The key of the change a payload reports, the same for its delivery and its replay; empty when it names none."""
    if (event, action) == ("pull_request_review", "submitted"):
        return _review_identity(payload)
    repo_id = object_id(part(payload, "repository"), "id")
    identity = _change_identity(event, action, payload)
    return f"github:{repo_id}:{event}:{identity}" if repo_id and identity else ""


def _idempotency_key(event: str, action: str, payload: RawAPIDict, delivery: str) -> str:
    if key := change_key(event, action, payload):
        return key
    if not delivery:
        msg = f"a GitHub {event or 'event'} with no change identity needs a delivery id"
        raise ValueError(msg)
    return f"github:{delivery}"


def _pushed_at(payload: RawAPIDict) -> datetime | None:
    # A push that deletes a branch names no head commit; its repository says when it was pushed, in epoch seconds.
    seconds = object_id(part(payload, "repository"), "pushed_at")
    return datetime.fromtimestamp(seconds, tz=UTC) if seconds and seconds < _LATEST_EVENT.timestamp() else None


def occurred_at(event: str, payload: RawAPIDict) -> datetime | None:
    path = TIMESTAMP_PATHS.get(event)
    stamp = text(part(payload, path[0]), path[1]) if path else ""
    if event == "push" and not stamp:
        return _pushed_at(payload)
    try:
        parsed = parse_datetime(stamp) if stamp else None
    except (ValueError, OverflowError):
        return None
    if parsed is None or not timezone.is_aware(parsed):
        return None
    return parsed if _EARLIEST_EVENT <= parsed.astimezone(UTC) < _LATEST_EVENT else None


def _thread_and_body(event: str, payload: RawAPIDict) -> tuple[str, str]:
    if event in _PULL_REQUEST_EVENTS:
        pull_request = part(payload, "pull_request")
        return _number(pull_request, "number"), text(pull_request, "title")
    if event == "issue_comment":
        return _number(part(payload, "issue"), "number"), text(part(payload, "comment"), "body")
    if event == "issues":
        issue = part(payload, "issue")
        return _number(issue, "number"), text(issue, "title")
    if event == "push":
        return text(payload, "ref"), text(part(payload, "head_commit"), "message")
    if event == "check_suite":
        suite = part(payload, "check_suite")
        return _number(suite, "id"), f"check suite: {text(suite, 'conclusion') or text(suite, 'status')}"
    return "", text(payload, "action")


def _actor(payload: RawAPIDict) -> str:
    return (
        login_of(payload.get("sender"))
        or login_of(part(payload, "review").get("user"))
        or text(part(payload, "pusher"), "name")
    )


def github_ingestion_record(
    *, event: str, payload: RawAPIDict, delivery: str, signer: str, origin: str
) -> IngestionRecord:
    action = text(payload, "action")[:_NAME_LIMIT]
    thread_ref, body = _thread_and_body(event, payload)
    when = occurred_at(event, payload)
    return IngestionRecord(
        source=IncomingEvent.Source.GITHUB,
        idempotency_key=_idempotency_key(event, action, payload, delivery),
        event_name=event[:_NAME_LIMIT],
        signer=signer,
        origin=origin,
        repo_key=repo_key(payload),
        action=action,
        occurred_at=when,
        actor=_actor(payload),
        channel_ref=text(part(payload, "repository"), "full_name"),
        thread_ref=thread_ref,
        body=body,
        payload_json=payload,
        dead_letter_reason=NO_TIME if event in TIMESTAMP_PATHS and when is None else "",
        settled=True,
    )
