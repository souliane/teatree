"""Every forge write route, one table keyed by forge: the writer's admission and the in-process guard read it.

A row names its path tail with placeholders; each side fills them in its own dialect, so the writer keeps its strict
patterns and the guard its broad ones, and both read the same rows.
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

UPLOAD: Final = "upload"
MERGE: Final = "merge"
GITLAB: Final = "gitlab"
GITHUB: Final = "github"


class Lane(StrEnum):
    NONE = ""
    PROJECT = "project"
    USER = "user"
    #: The factory GitHub App's own pull requests, written with a token the writer mints for the one repository.
    APP = "app"


@dataclass(frozen=True, slots=True)
class Route:
    method: str
    kind: str
    tail: str
    writer: Lane = Lane.NONE
    #: The write changes one comment, whose author the guard reads and checks before it is sent.
    comment_author: bool = False


@dataclass(frozen=True, slots=True)
class Dialect:
    project: str
    number: str
    discussion: str
    repository: str


WRITER: Final = Dialect(
    project=r"[0-9]+|[A-Za-z0-9_.%-]+",
    number=r"[0-9]+",
    discussion=r"[0-9a-f]+",
    repository=r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",
)
GUARD: Final = Dialect(project=r"[^/]+", number=r"\d+", discussion=r"[^/]+", repository=r"[^/]+/[^/]+")

_P, _U = Lane.PROJECT, Lane.USER
_LABELS = r"(?P<collection>labels)(?:/[A-Za-z0-9_.%-]+)?"

_PREFIX: Final = {GITLAB: "projects/(?P<project>{project})/", GITHUB: "repos/(?P<project>{repository})/"}
ROUTES: Final[dict[str, tuple[Route, ...]]] = {
    GITLAB: (
        Route("POST", "note", "{item}/notes", _P),
        Route("POST", "note", "{mr}/discussions/{discussion}/notes", _P),
        Route("PUT", "note_edit", "{item}/notes/{n}", _P),
        Route("DELETE", "note_delete", "{item}/notes/{n}", _P),
        Route("POST", "discussion", "{mr}/discussions", _P),
        Route("PUT", "resolve", "{mr}/discussions/{discussion}", _P),
        Route("PUT", "resolve", "{mr}/discussions/{discussion}/notes/{n}", _P),
        Route("POST", "draft_note", "{mr}/draft_notes", _P),
        Route("PUT", "note_edit", "{mr}/draft_notes/{n}", _P),
        Route("DELETE", "note_delete", "{mr}/draft_notes/{n}", _P),
        Route("POST", "publish_drafts", "{mr}/draft_notes/bulk_publish", _P),
        Route("PUT", "publish_drafts", "{mr}/draft_notes/{n}/publish", _P),
        Route("POST", "approve", "{mr}/approve", _P),
        Route("POST", "unapprove", "{mr}/unapprove", _P),
        Route("PUT", MERGE, "{mr}/merge", _P),
        Route("POST", MERGE, "merge_trains/{mr}", _P),
        Route("POST", "auto_merge_cancel", "{mr}/cancel_merge_when_pipeline_succeeds", _P),
        Route("POST", "mr_create", "(?P<collection>merge_requests)", _U),
        Route("PUT", "mr_edit", "{mr}", _U),
        Route("POST", "issue_create", "(?P<collection>issues)", _P),
        Route("PUT", "issue_edit", "{issue}", _P),
        Route("POST", "label", _LABELS, _P),
        Route("PUT", "label", _LABELS, _P),
        Route("DELETE", "label", _LABELS, _P),
        Route("DELETE", "item_delete", "{item}"),
        Route("POST", "pipeline_cancel", "pipelines/{n}/cancel"),
        Route("POST", "pipeline_create", "pipelines?"),
        Route("POST", UPLOAD, "(?P<collection>uploads)", _P),
    ),
    GITHUB: (
        Route("POST", "issue_create", "(?P<collection>issues)"),
        Route("PATCH", "issue_edit", "{issue}"),
        Route("POST", "note", "{issue}/comments"),
        Route("PATCH", "note_edit", "(?P<collection>issues)/comments/{n}", comment_author=True),
        Route("DELETE", "note_delete", "(?P<collection>issues)/comments/{n}", comment_author=True),
        Route("POST", "label_add", "{issue}/labels"),
        Route("DELETE", "label_remove", "{issue}/labels/[^/]+"),
        Route("POST", "assignee_add", "{issue}/assignees"),
        Route("POST", "mr_create", "(?P<collection>pulls)", Lane.APP),
        Route("PATCH", "mr_edit", "{pull}", Lane.APP),
        Route("POST", "review", "{pull}/reviews"),
        Route("POST", "note", "{pull}/comments"),
        Route("PATCH", "note_edit", "pulls/comments/{n}", comment_author=True),
        Route("DELETE", "note_delete", "pulls/comments/{n}", comment_author=True),
        Route("PUT", MERGE, "{pull}/merge"),
        Route("POST", "hook_create", "(?P<collection>hooks)"),
    ),
}
#: The GraphQL mutations a forge's write may carry; any other is refused.
GRAPHQL_MUTATIONS: Final = {GITHUB: {"resolveReviewThread": "threadId"}}

_PLACEHOLDER = re.compile(r"\{(project|repository|item|mr|pull|issue|n|discussion)\}")


@dataclass(frozen=True, slots=True)
class Compiled:
    method: str
    kind: str
    writer: Lane
    pattern: re.Pattern[str]
    comment_author: bool = False


def _filled(template: str, dialect: Dialect) -> str:
    n = f"(?P<iid>{dialect.number})"
    names = {
        "project": dialect.project,
        "repository": dialect.repository,
        "pull": f"(?P<collection>pulls)/{n}",
        "item": f"(?P<collection>merge_requests|issues)/{n}",
        "mr": f"(?P<collection>merge_requests)/{n}",
        "issue": f"(?P<collection>issues)/{n}",
        "n": dialect.number,
        "discussion": dialect.discussion,
    }
    return _PLACEHOLDER.sub(lambda found: names[found[1]], template)


def compiled(forge: str, dialect: Dialect) -> tuple[Compiled, ...]:
    prefix = _filled(_PREFIX[forge], dialect)
    return tuple(
        Compiled(
            route.method,
            route.kind,
            route.writer,
            re.compile(prefix + _filled(route.tail, dialect)),
            route.comment_author,
        )
        for route in ROUTES[forge]
    )


WRITER_ROUTES: Final = {forge: compiled(forge, WRITER) for forge in ROUTES}
GUARD_ROUTES: Final = {forge: compiled(forge, GUARD) for forge in ROUTES}


def with_project_ref(endpoint: str, project_ref: str, *, forge: str) -> str:
    head, _, resource = endpoint.lstrip("/").partition("/")
    parts = resource.split("/", 2 if forge == GITHUB else 1)
    tail = parts[2:] if forge == GITHUB else parts[1:]
    return "/".join((head, project_ref, *tail))
