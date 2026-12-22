from collections.abc import Callable, Collection, Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Final
from urllib.parse import unquote

from teatree.core.intake.github_events import HOOK_EVENTS
from teatree.core.self_forge_identities import issue_author_is_self
from teatree.forge_writes.quick_actions import neutralize_quick_actions
from teatree.forge_writes.request import WriteRequest
from teatree.forge_writes.routes import GITLAB
from teatree.utils.forge_write_request import classify_mutation
from teatree.utils.graphql_document import GraphqlRefusalError
from teatree.utils.receiver_address import RECEIVER_URL_SETTING, github_hook_url
from teatree.utils.url_slug import ProjectLocation
from teatree.visibility import LABEL_SCOPE, hidden_label

TEXT_FIELDS: Final = ("body", "note", "description")
_LABEL_FIELDS: Final = ("labels", "add_labels", "remove_labels")
_PRESENCE_FIELDS: Final = frozenset({"add_labels", "remove_labels"})
#: Kinds whose `labels` field adds to the item's labels rather than replacing them.
_ADDS_LABELS: Final = frozenset({"label_add"})
#: Off the route table, or a person's act that only the writer's owner verb takes.
_NOT_ROUTED: Final = frozenset({"other", "item_other"})
_OWNER_VERBS: Final = frozenset({"approve", "unapprove", "merge"})
_COMMENT_EVENTS: Final = frozenset({None, "COMMENT"})


def _mutation_refusal(forge: str, payload: object) -> str:
    try:
        classify_mutation(forge, payload)
    except GraphqlRefusalError as refused:
        return f"the {forge} GraphQL write is withheld: {refused}"
    return ""


def _hook_refusal(payload: object) -> str:
    """Why a new repository hook is refused: it delivers anywhere but the receiver, unsigned, unverified or too much."""
    if not (wanted := github_hook_url()):
        return f"{RECEIVER_URL_SETTING} names no https receiver, so no repository hook is created"
    hook = payload if isinstance(payload, Mapping) else {}
    config, events = hook.get("config"), hook.get("events")
    config = config if isinstance(config, Mapping) else {}
    secret = config.get("secret")
    problems = [
        *(["it delivers elsewhere than the receiver"] if config.get("url") != wanted else []),
        *(["its content type is not json"] if config.get("content_type") != "json" else []),
        *(["it carries no secret"] if not isinstance(secret, str) or not secret else []),
        *(["it does not verify TLS"] if config.get("insecure_ssl") not in {"0", 0} else []),
        *(["it asks for events the receiver does not take"] if not _taken_events(events) else []),
    ]
    return f"the repository hook is refused: {'; '.join(problems)}" if problems else ""


def _taken_events(events: object) -> bool:
    return isinstance(events, list) and bool(events) and all(event in HOOK_EVENTS for event in events)


#: The routed writes whose payload decides alone whether they go: one mutation, one hook to the receiver.
_PAYLOAD_REFUSALS: Final[dict[str, Callable[[str, object], str]]] = {
    "graphql_mutation": _mutation_refusal,
    "hook_create": lambda _forge, payload: _hook_refusal(payload),
}


def unrouted_refusal(request: WriteRequest, payload: object) -> str:
    """Why a write the forge's route table does not admit is refused; every forge but GitLab refuses by default."""
    if request.forge == GITLAB:
        return ""
    if (refusal := _PAYLOAD_REFUSALS.get(request.kind)) is not None:
        return refusal(request.forge, payload)
    if request.kind in _NOT_ROUTED:
        return f"{request.method} {request.endpoint} is not in the {request.forge} write route table"
    if request.kind in _OWNER_VERBS:
        return f"a {request.kind} is a person's act, which only the forge writer's owner verb takes"
    event = payload.get("event") if isinstance(payload, Mapping) else None
    if request.kind == "review" and event not in _COMMENT_EVENTS:
        return f"a review with event {event} is a person's act, which only the forge writer's owner verb takes"
    return ""


def escape_text_fields(payload: object) -> object:
    if not isinstance(payload, Mapping):
        return payload
    return {
        key: neutralize_quick_actions(value) if key in TEXT_FIELDS and isinstance(value, str) else value
        for key, value in payload.items()
    }


class UnreadableLabelError(ValueError):
    pass


def _label_name(entry: object) -> str:
    name = entry.get("name") if isinstance(entry, Mapping) else entry
    if not isinstance(name, str):
        msg = f"a label entry ({type(entry).__name__}) names no label, so the labels cannot be checked"
        raise UnreadableLabelError(msg)
    if "," in name:
        msg = f"a label name {name!r} holds a comma, which a forge may read as two labels, so it cannot be checked"
        raise UnreadableLabelError(msg)
    return name


def _names(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return value.split(",")
    if isinstance(value, Mapping):
        return [_label_name(value)]
    if isinstance(value, list | tuple):
        return [_label_name(item) for item in value]
    msg = f"a label field ({type(value).__name__}) is neither text, a label nor a list, so it cannot be checked"
    raise UnreadableLabelError(msg)


def _named_labels(payload: Mapping[str, object], fields: Sequence[str]) -> list[str]:
    return [name.strip() for field in fields for name in _names(payload.get(field)) if name.strip()]


def _labels_of(request: WriteRequest, payload: object) -> list[str]:
    """Every label *payload* names, a removal's from its path; an entry this cannot read is refused, never skipped."""
    if request.kind == "label_remove":
        name = unquote(request.endpoint.rsplit("/", 1)[-1]).strip()
        if payload not in (None, {}) or not name:
            msg = "a label removal names its one label in its path and carries no body, so it cannot be checked"
            raise UnreadableLabelError(msg)
        return [_label_name(name)]
    if isinstance(payload, list | tuple) and request.kind in _ADDS_LABELS:
        return [name.strip() for name in _names(payload) if name.strip()]
    return _named_labels(payload, _LABEL_FIELDS) if isinstance(payload, Mapping) else []


def label_refusal(request: WriteRequest, payload: object, allowlist: Sequence[str], *, api_url: str = "") -> str:
    """Why a write's labels are refused; *api_url*, the forge it goes to, lets a project only its person sees in."""
    try:
        named = _labels_of(request, payload)
    except UnreadableLabelError as refused:
        return str(refused)
    if isinstance(payload, Mapping) and request.edits_item and request.kind not in _ADDS_LABELS and "labels" in payload:
        return "`labels` on an edit replaces every label on the item, so it would drop other people's"
    project = ProjectLocation.of(api_url)._replace(path=request.project_path).url
    outside = [
        label
        for label in named
        if hidden_label(label, project)
        or not any(fnmatchcase(label.casefold(), pattern.casefold()) for pattern in allowlist)
    ]
    return f"labels outside the allowlist: {', '.join(outside)}" if outside else ""


def colleague_refusal(request: WriteRequest, *, author: str, identities: Collection[str], exempt: bool) -> str:
    if not (request.edits_item or request.comment_author) or exempt or issue_author_is_self(author, identities):
        return ""
    edited = f"the comment {request.endpoint}" if request.comment_author else request.item_path
    return f"{edited} is authored by {author or 'an unreadable author'}, not by us, so it is not edited"


def presence_exemption(request: WriteRequest, payload: object, *, factory_slugs: Collection[str]) -> bool:
    if request.kind != "issue_edit" or request.project_path not in factory_slugs:
        return False
    if not isinstance(payload, Mapping) or not payload or not set(payload) <= _PRESENCE_FIELDS:
        return False
    try:
        labels = _named_labels(payload, ("add_labels", "remove_labels"))
    except UnreadableLabelError:
        return False
    return all(label.startswith(LABEL_SCOPE) for label in labels)
