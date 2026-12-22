import base64
import datetime as dt
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from typing import ClassVar, cast
from urllib.parse import quote

import httpx

from teatree.backends.gitlab.approval_at_head import Approvals, head_pushed_at
from teatree.backends.gitlab.approval_at_head import approvers_at as approvers_at_since_push
from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.backends.gitlab.merge_request_approval import MergeRequestApproval, open_merge_request_head
from teatree.backends.gitlab.merge_trains import train_car_endpoint
from teatree.config.closed_projects import refuse_write
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base
from teatree.forge_credentials import ForgeTokenState, resolve_url_token
from teatree.source_activity.actors import ForgeActors, username
from teatree.types import RawAPIDict
from teatree.url_classify import repo_and_iid
from teatree.utils.gitlab_project_path import canonical_project_path, mr_commits_endpoint

GATE_NOTE_MARKER = "<!-- factory-merge-gates -->"


class MergeRequestUnreadableError(RuntimeError):
    def __init__(self, url: str, what: str) -> None:
        super().__init__(f"cannot read the {what} of {url}")


@dataclass(frozen=True, slots=True)
class GitLabMergeRequest:
    url: str
    project: str
    iid: int
    client: GitLabHTTPClient

    @classmethod
    def for_url(cls, url: str) -> "GitLabMergeRequest":
        parsed = repo_and_iid(url)
        try:
            base_url = trusted_forge_base(url)
        except UntrustedForgeHostError as exc:
            raise MergeRequestUnreadableError(url, "token (its host is not the configured forge)") from exc
        resolution = resolve_url_token(url, credential="gitlab_token")
        if parsed is None or resolution.state is not ForgeTokenState.TOKEN:
            raise MergeRequestUnreadableError(url, "token")
        project, iid = parsed
        client = GitLabHTTPClient(token=resolution.token, base_url=base_url)
        return cls(url=url, project=project, iid=iid, client=client)

    @property
    def slug(self) -> str:
        return self.project

    open_head: ClassVar[Callable[[RawAPIDict], str]] = staticmethod(open_merge_request_head)

    @property
    def token(self) -> str:
        return self.client.token

    def detail(self) -> RawAPIDict:
        return self._object(f"{self._project_path}/merge_requests/{self.iid}", "merge request")

    def approvals(self) -> RawAPIDict:
        return self._object(f"{self._project_path}/merge_requests/{self.iid}/approvals", "approvals")

    def discussions(self) -> list[RawAPIDict]:
        discussions = self._objects(
            f"{self._project_path}/merge_requests/{self.iid}/discussions?per_page=100", "discussions"
        )
        for discussion in discussions:
            entries = discussion.get("notes")
            if not isinstance(entries, list) or not all(isinstance(note, dict) for note in entries):
                raise MergeRequestUnreadableError(self.url, "discussion notes")
        return discussions

    def project_settings(self) -> RawAPIDict:
        return self._object(self._project_path, "project")

    def compare(self, base: str, head: str) -> RawAPIDict:
        return self._object(f"{self._project_path}/repository/compare?from={base}&to={head}", "comparison")

    def file_text(self, path: str, ref: str) -> str:
        try:
            data = self._object(f"{self._project_path}/repository/files/{quote(path, safe='')}?ref={ref}", "file")
        except httpx.HTTPStatusError as missing:
            if missing.response.status_code == httpx.codes.NOT_FOUND:
                return ""
            raise
        return base64.b64decode(str(data.get("content") or "")).decode("utf-8")

    def train_car(self) -> RawAPIDict | None:
        """The request's car on its project's merge train, ``None`` when it is not on the train."""
        try:
            return self._object(train_car_endpoint(self._project_path, self.iid), "merge train car")
        except httpx.HTTPStatusError as missing:
            if missing.response.status_code == httpx.codes.NOT_FOUND:
                return None
            raise

    def leave_train(self) -> None:
        refuse_write(self.project)
        self.client.post_json(f"{self._project_path}/merge_requests/{self.iid}/cancel_merge_when_pipeline_succeeds")

    def approve_as_the_owner(self, head: str) -> int:
        """Approve exactly *head* with this client's login, the owner's, as the review gate decided. The HTTP status."""
        refuse_write(self.project)
        approval = MergeRequestApproval(self._project_path, self.iid, head)
        return approval.send(
            self.client.post_status, read=self.detail, as_owner_of=canonical_project_path(self.project)
        )

    def pipelines(self) -> list[RawAPIDict]:
        return self._objects(f"{self._project_path}/merge_requests/{self.iid}/pipelines?per_page=20", "pipelines")

    @staticmethod
    def is_connection_failure(error: Exception) -> bool:
        return GitLabHTTPClient.is_connection_failure(error)

    def current_username(self) -> str:
        return username(self._object("user", "token owner"))

    def gate_note(self, author: str) -> RawAPIDict | None:
        listed = self.client.get_json_paginated(f"{self._notes_path}?per_page=100&sort=asc")
        return next(
            (
                note
                for note in listed
                if GATE_NOTE_MARKER in str(note.get("body")) and username(note.get("author")) == author
            ),
            None,
        )

    def post_note(self, body: str) -> None:
        refuse_write(self.project)
        self.client.post_json(self._notes_path, {"body": body})

    def edit_gate_note(self, note_id: int, body: str) -> None:
        refuse_write(self.project)
        self.client.put_json(f"{self._notes_path}/{note_id}", {"body": body})

    def reviewer_action_times(self, *, ours: Collection[str]) -> list[dt.datetime]:
        """When each colleague wrote a note or approved."""
        approvals = [entry for entry in self.approvals().get("approved_by") or [] if isinstance(entry, dict)]
        return [
            *reviewer_note_times(self.discussions(), ours=ours),
            *(
                dt.datetime.fromisoformat(str(entry["approved_at"]))
                for entry in approvals
                if entry.get("approved_at") and colleague_login(entry.get("user"), ours=ours)
            ),
        ]

    def versions(self) -> list[RawAPIDict]:
        return self.client.get_json_paginated(f"{self._project_path}/merge_requests/{self.iid}/versions?per_page=100")

    def changes(self) -> list[RawAPIDict]:
        return self._objects(f"{self._project_path}/merge_requests/{self.iid}/diffs?per_page=100", "changes")

    def commits(self) -> list[RawAPIDict]:
        return self._objects(mr_commits_endpoint(self._project_path, self.iid), "commits")

    def head_pushed_at(self, head: str) -> dt.datetime:
        pushed = head_pushed_at(self.versions(), head)
        if pushed is None:
            raise MergeRequestUnreadableError(self.url, f"push of head {head[:8]}")
        return pushed

    @property
    def _notes_path(self) -> str:
        return f"{self._project_path}/merge_requests/{self.iid}/notes"

    @property
    def _project_path(self) -> str:
        return f"projects/{quote(self.project, safe='')}"

    def _objects(self, endpoint: str, what: str) -> list[RawAPIDict]:
        try:
            listed = self.client.get_json_paginated(endpoint, require_list=True)
        except (TypeError, ValueError) as malformed:
            raise MergeRequestUnreadableError(self.url, what) from malformed
        if not all(isinstance(item, dict) for item in listed):
            raise MergeRequestUnreadableError(self.url, what)
        return listed

    def _object(self, endpoint: str, what: str) -> RawAPIDict:
        data = self.client.get_json(endpoint)
        if not isinstance(data, dict):
            raise MergeRequestUnreadableError(self.url, what)
        return data


def notes(discussions: list[RawAPIDict]) -> Iterator[RawAPIDict]:
    for discussion in discussions:
        entries = discussion.get("notes")
        for note in entries if isinstance(entries, list) else ():
            if isinstance(note, dict) and GATE_NOTE_MARKER not in str(note.get("body")):
                yield cast("RawAPIDict", note)


def unresolved_threads(discussions: list[RawAPIDict]) -> int:
    return sum(1 for note in notes(discussions) if note.get("resolvable") and not note.get("resolved"))


def open_thread_ids(discussions: list[RawAPIDict]) -> frozenset[str]:
    """The ids of the discussions that still hold an unresolved, resolvable note."""
    return frozenset(
        str(discussion.get("id"))
        for discussion in discussions
        if any(note.get("resolvable") and not note.get("resolved") for note in notes([discussion]))
    )


def unanswered_threads(discussions: list[RawAPIDict], *, ours: Collection[str]) -> int:
    """Open threads whose last word is a colleague's; one the owner answered last waits on the reviewer."""
    count = 0
    actors = ForgeActors.of(ours)
    for discussion in discussions:
        thread = [note for note in notes([discussion]) if not note.get("system")]
        unresolved = any(note.get("resolvable") and not note.get("resolved") for note in thread)
        if unresolved and not actors.is_self(thread[-1].get("author")):
            count += 1
    return count


def colleague_login(user: object, *, ours: Collection[str]) -> str:
    return ForgeActors.of(ours).colleague_login(user)


def reviewer_note_times(discussions: list[RawAPIDict], *, ours: Collection[str]) -> list[dt.datetime]:
    return [
        dt.datetime.fromisoformat(str(note["created_at"]))
        for note in notes(discussions)
        if not note.get("system") and colleague_login(note.get("author"), ours=ours)
    ]


def approvers_at(
    approvals: RawAPIDict,
    *,
    since: dt.datetime,
    discussions: list[RawAPIDict] | None = None,
    counted: Collection[str] | None = None,
) -> set[str]:
    return approvers_at_since_push(approvals, since=since, notes=notes(discussions or []), counted=counted)


def approvals_for_head(merge_request: GitLabMergeRequest, head: str) -> RawAPIDict:
    payload = merge_request.approvals()
    if not head or GitLabMergeRequest.open_head(merge_request.detail()) != head:
        raise MergeRequestUnreadableError(merge_request.url, f"approval head {head[:8]}")
    if Approvals.rule_state(payload) is None:
        raise MergeRequestUnreadableError(merge_request.url, f"approval rules or approvers for {head[:8]}")
    return payload


def approved_at_head(merge_request: GitLabMergeRequest, head: str, login: str) -> bool:
    pushed = merge_request.head_pushed_at(head)
    return login.casefold() in approvers_at(
        approvals_for_head(merge_request, head),
        since=pushed,
        discussions=merge_request.discussions(),
        counted={login.casefold()},
    )


def approved_by(approvals: RawAPIDict) -> set[str]:
    entries = approvals.get("approved_by")
    return {
        username(cast("RawAPIDict", entry).get("user"))
        for entry in (entries if isinstance(entries, list) else ())
        if isinstance(entry, dict)
    }
