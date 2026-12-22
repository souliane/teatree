"""The routes the writer admits: comments, resolves, issues, labels, image uploads, approvals, merges, user MRs."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict, cast

from teatree.forge_writer.owner_request import product_repository_when_read
from teatree.forge_writes.routes import GITHUB, GITLAB, UPLOAD, WRITER_ROUTES, Compiled, Lane
from teatree.utils.forge_repository import canonical_github_repository
from teatree.utils.gitlab_project_path import canonical_project_path

UPLOAD_KIND = UPLOAD
_USER_TEXT_FIELDS = frozenset({"title", "description"})
USER_EDIT_FIELDS = _USER_TEXT_FIELDS | {"squash"}
USER_CREATE_FIELDS = _USER_TEXT_FIELDS | {"source_branch", "target_branch"}
_USER_FLAG_FIELDS = frozenset({"squash"})
APP_EDIT_FIELDS = frozenset({"title", "body"})
APP_CREATE_FIELDS = APP_EDIT_FIELDS | {"head", "base", "draft"}
_REFUSAL_ECHO = 80
_METHOD_ECHO = 12
_ROUTES = WRITER_ROUTES[GITLAB]
_APP_ROUTES = tuple(row for row in WRITER_ROUTES[GITHUB] if row.writer is Lane.APP)

PRODUCT_WRITE_KINDS = frozenset(row.kind for row in _ROUTES if row.writer is Lane.PROJECT)


class PolicyRefusalError(ValueError):
    def __init__(self, method: str, endpoint: str) -> None:
        verb = method.upper()[:_METHOD_ECHO]
        super().__init__(f"{verb!r} {endpoint[:_REFUSAL_ECHO]!r} is not a comment on a merge request or issue")


class RuleRefusalError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Admitted:
    kind: str
    project_ref: str
    item: str
    lane: str = "project"

    @property
    def forge(self) -> str:
        return GITHUB if self.lane == Lane.APP else GITLAB


def _admitted(rows: tuple[Compiled, ...], lane: Lane, verb: str, path: str) -> Admitted | None:
    canonical = canonical_github_repository if lane is Lane.APP else canonical_project_path
    for row in rows:
        matched = row.pattern.fullmatch(path)
        if (
            row.writer is lane
            and row.method == verb
            and matched
            and (matched["project"].isdecimal() or canonical(matched["project"]))
        ):
            iid = matched.groupdict().get("iid")
            item = f"{matched['collection']}/{iid.lstrip('0') or '0'}" if iid else matched["collection"]
            return Admitted(kind=row.kind, project_ref=matched["project"], item=item, lane=lane.value)
    return None


def admit(method: str, endpoint: str, *, allow_user: bool = False, allow_app: bool = False) -> Admitted:
    """The writer's lane for a write: a GitLab project or user write, or the GitHub App's own pull request."""
    verb, path = method.upper(), endpoint.removeprefix("/")
    lanes = [
        (_ROUTES, Lane.PROJECT),
        *([(_ROUTES, Lane.USER)] if allow_user else []),
        *([(_APP_ROUTES, Lane.APP)] if allow_app else []),
    ]
    if (found := next((hit for rows, lane in lanes if (hit := _admitted(rows, lane, verb, path))), None)) is not None:
        return found
    raise PolicyRefusalError(method, endpoint)


class AppPullRequestFields(TypedDict, total=False):
    title: str
    body: str
    head: str
    base: str
    draft: bool


def authored_by(item: object, *, author_key: str, account: Mapping[str, object]) -> bool:
    """Whether *item*'s author (its *author_key* node) is the lane's own *account*: every field of it equal.

    A lane edits only a request its own account opened: the user lane's account by id, the App's bot by login and type.
    """
    author = item.get(author_key) if isinstance(item, Mapping) else None
    return isinstance(author, Mapping) and all(author.get(name) == value for name, value in account.items())


def app_payload(admitted: Admitted, payload: object) -> AppPullRequestFields:
    """The App's pull request fields: a title and a body, and on creation its branches and draft flag; nothing else."""
    allowed = APP_CREATE_FIELDS if admitted.kind == "mr_create" else APP_EDIT_FIELDS
    if not isinstance(payload, dict) or not payload or not payload.keys() <= allowed:
        msg = "the App writes only a pull request's title and body, and its branches and draft flag when it opens it"
        raise ValueError(msg)
    if admitted.kind == "mr_create" and not all(
        isinstance(payload.get(name), str) and payload[name] for name in ("title", "head", "base")
    ):
        msg = "a new pull request needs a title, a head branch and a base branch"
        raise ValueError(msg)
    return cast("AppPullRequestFields", payload.copy())


def _carries_only(payload: object, allowed: frozenset[str]) -> bool:
    return (
        isinstance(payload, dict)
        and bool(payload)
        and payload.keys() <= allowed
        and all(isinstance(value, bool if name in _USER_FLAG_FIELDS else str) for name, value in payload.items())
    )


def user_payload(admitted: Admitted, payload: object) -> dict[str, str | bool]:
    allowed = USER_CREATE_FIELDS if admitted.kind == "mr_create" else USER_EDIT_FIELDS
    if not _carries_only(payload, allowed):
        msg = (
            "the user lane accepts only title and description, the squash flag on an edit, and source/target branch "
            "on creation"
        )
        raise ValueError(msg)
    if admitted.kind == "mr_create" and (not payload.get("source_branch") or not payload.get("title")):
        msg = "a new merge request needs source_branch and title"
        raise ValueError(msg)
    return payload.copy()


def person_edit_refusal(project: str, fields: object, merge_request: object) -> str:
    """Why a person's login may not make this edit of a product merge request; ``""`` when it may, or elsewhere."""
    product = product_repository_when_read(project)
    if product is False:
        return ""
    if product is None:
        return f"the class of {project} cannot be read, so none of its merge requests is edited"
    if not _carries_only(fields, USER_EDIT_FIELDS):
        return f"an edit of a product merge request carries only {', '.join(sorted(USER_EDIT_FIELDS))}"
    state = merge_request.get("state") if isinstance(merge_request, Mapping) else None
    if state != "opened":
        return f"the merge request is {state or 'in a state that cannot be read'}, and only an open one is edited"
    return ""
