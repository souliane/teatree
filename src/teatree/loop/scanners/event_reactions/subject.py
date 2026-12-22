"""What a forge event is about, read once per forge, so each reaction is written once and serves both forges.

GitLab's arm reads its hook payloads (``merge_request_ref``); GitHub's reads its deliveries. A field an event
does not carry reads as ``None``, and the reaction then does nothing, as it does for an unrelated event.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.intake.forge_payload import body_of, web_page_of
from teatree.core.views._github_record import object_id, part, text
from teatree.core.views._gitlab_subject import merge_request_ref, merge_request_url
from teatree.types import RawAPIDict
from teatree.utils.forge import pull_request_url

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent

_GITHUB_PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_review", "pull_request_review_comment"})


@dataclass(frozen=True, slots=True)
class RequestSubject:
    """The merge or pull request an event is about, at the head it names."""

    project: str
    iid: int
    head_sha: str
    url: str
    title: str


@dataclass(frozen=True, slots=True)
class BranchRun:
    """A pipeline or check suite that names no request, on the branch it ran on."""

    project: str
    branch: str
    head_sha: str


@dataclass(frozen=True, slots=True)
class IssueText:
    """An issue's address and description, with the previous and current text when the event carries an edit."""

    url: str
    description: str
    edit: object


def _gitlab_request(payload: RawAPIDict) -> RequestSubject | None:
    if (ref := merge_request_ref(payload)) is None:
        return None
    holder = "object_attributes" if payload.get("object_kind") == "merge_request" else "merge_request"
    return RequestSubject(
        ref.project, ref.iid, ref.head_sha, merge_request_url(payload), text(part(payload, holder), "title")
    )


def _github_request(event_name: str, payload: RawAPIDict) -> RequestSubject | None:
    project = text(part(payload, "repository"), "full_name")
    if event_name in _GITHUB_PULL_REQUEST_EVENTS:
        pull = part(payload, "pull_request")
        number, head = object_id(pull, "number"), text(part(pull, "head"), "sha")
        url, title = web_page_of(pull), text(pull, "title")
    elif event_name == "check_suite":
        suite = part(payload, "check_suite")
        pulls = suite.get("pull_requests")
        first = pulls[0] if isinstance(pulls, list) and pulls and isinstance(pulls[0], dict) else {}
        number, head = object_id(first, "number"), text(suite, "head_sha")
        url, title = (pull_request_url("github", project, number) if number and project else ""), ""
    else:
        return None
    return RequestSubject(project, number, head, url, title) if project and number else None


def request_subject(event: "IncomingEvent") -> RequestSubject | None:
    payload = event.payload_json or {}
    return _github_request(event.event_name, payload) if event.source == "github" else _gitlab_request(payload)


def branch_run(event: "IncomingEvent") -> BranchRun | None:
    """A finished run on a branch, with no request named; a tag's or a fully named ref's run is none."""
    payload = event.payload_json or {}
    if event.source == "github":
        suite = part(payload, "check_suite") if event.event_name == "check_suite" else {}
        if suite.get("pull_requests"):
            return None
        project, branch, sha = (
            text(part(payload, "repository"), "full_name"),
            text(suite, "head_branch"),
            text(suite, "head_sha"),
        )
    else:
        attributes = part(payload, "object_attributes")
        if payload.get("merge_request") or attributes.get("tag"):
            return None
        project = text(part(payload, "project"), "path_with_namespace")
        branch, sha = text(attributes, "ref"), text(attributes, "sha")
    return BranchRun(project, branch, sha) if project and branch and sha and not branch.startswith("refs/") else None


def issue_text(event: "IncomingEvent") -> IssueText | None:
    payload = event.payload_json or {}
    if event.source == "github":
        issue = part(payload, "issue")
        previous = part(part(payload, "changes"), "body").get("from")
        url, description = web_page_of(issue), body_of(issue)
        edit: object = {"previous": previous, "current": description} if isinstance(previous, str) else None
    else:
        attributes = part(payload, "object_attributes")
        url, description = text(attributes, "url"), attributes.get("description")
        changes = payload.get("changes")
        edit = changes.get("description") if isinstance(changes, dict) else None
    return IssueText(url, description, edit) if url and isinstance(description, str) else None
