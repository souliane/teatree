"""A stateful GitLab at the forge HTTP seam: merge requests, their reviewers, and every write the factory makes."""

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from collections.abc import Callable

API = "https://gitlab.com/api/v4"
_CREATED = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(days=2)
CREATED_AT = f"{_CREATED:%Y-%m-%dT%H:%M:%SZ}"
AN_HOUR_LATER = f"{_CREATED + dt.timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}"


@dataclass
class MergeRequest:
    project: str
    iid: int
    author: str
    head: str
    reviewers: list[str] = field(default_factory=list)
    title: str = "feat: a colleague's change"
    draft: bool = False
    state: str = "opened"
    pushed_at: str = CREATED_AT
    project_id: int = 0
    diff: str = "@@ -1,2 +1,3 @@\n line one\n+a new line\n line two\n"
    path: str = "src/app/module.py"
    branch: str = ""
    notes: list[RawAPIDict] = field(default_factory=list)
    approved_by: list[str] = field(default_factory=list)
    approved_at: dict[str, str] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"https://gitlab.com/{self.project}/-/merge_requests/{self.iid}"

    def as_api(self, users: "dict[str, int]") -> RawAPIDict:
        return {
            "id": self.project_id * 1000 + self.iid,
            "iid": self.iid,
            "project_id": self.project_id,
            "web_url": self.url,
            "title": self.title,
            "description": "What and why.",
            "state": self.state,
            "draft": self.draft,
            "work_in_progress": self.draft,
            "author": {"username": self.author, "id": users[self.author], "bot": False},
            "reviewers": [{"username": name, "id": users[name]} for name in self.reviewers],
            "assignees": [],
            "sha": self.head,
            "diff_refs": {"base_sha": "b" * 40, "head_sha": self.head, "start_sha": "b" * 40},
            "source_branch": self.branch or f"feature-{self.iid}",
            "target_branch": "main",
            "source_project_id": self.project_id,
            "target_project_id": self.project_id,
            "created_at": CREATED_AT,
            "updated_at": self.pushed_at,
            "labels": [],
            "upvotes": 0,
            "references": {"full": f"{self.project}!{self.iid}"},
            "detailed_merge_status": "mergeable",
            "has_conflicts": False,
            "user_notes_count": len(self.notes),
        }


@dataclass
class FakeGitlab:
    """Answers the reads from the merge requests it holds; records each write and each read it cannot answer."""

    owner: str
    users: dict[str, int] = field(default_factory=dict)
    merge_requests: list[MergeRequest] = field(default_factory=list)
    writes: list[tuple[str, str, RawAPIDict, str]] = field(default_factory=list)
    unanswered: list[str] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)
    projects: dict[str, int] = field(default_factory=dict)
    bots: set[str] = field(default_factory=set)

    def declare(self, *paths: str) -> None:
        for path in paths:
            self.projects.setdefault(path, 10 + len(self.projects))

    def add(self, merge_request: MergeRequest) -> MergeRequest:
        for name in (merge_request.author, *merge_request.reviewers):
            self.users.setdefault(name, 100 + len(self.users))
        self.declare(merge_request.project)
        merge_request.project_id = self.projects[merge_request.project]
        self.merge_requests.append(merge_request)
        return merge_request

    # -- the ForgeSession surface ------------------------------------------------------------------------------------

    def get(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: float = 0, **_: object
    ) -> httpx.Response:
        return self._answer("GET", url, None, headers)

    def post(
        self, url: str, *, headers: dict[str, str] | None = None, json: object = None, **_: object
    ) -> httpx.Response:
        return self._answer("POST", url, json, headers)

    def put(
        self, url: str, *, headers: dict[str, str] | None = None, json: object = None, **_: object
    ) -> httpx.Response:
        return self._answer("PUT", url, json, headers)

    def delete(self, url: str, *, headers: dict[str, str] | None = None, **_: object) -> httpx.Response:
        return self._answer("DELETE", url, None, headers)

    # -- routing ------------------------------------------------------------------------------------------------------

    def _answer(self, method: str, url: str, body: object, headers: dict[str, str] | None) -> httpx.Response:
        token = (headers or {}).get("PRIVATE-TOKEN", "") or (headers or {}).get("Authorization", "")
        parts = urlsplit(url)
        path = unquote(parts.path.removeprefix("/api/v4"))
        query = {key: values[-1] for key, values in parse_qs(parts.query).items()}
        self.requests.append(f"{method} {path}")
        if method != "GET":
            self.writes.append((method, path, body if isinstance(body, dict) else {"body": body}, token))
        status, payload = self._route(method, path, query, body)
        if status == 404 and method == "GET":
            self.unanswered.append(f"{method} {path}?{parts.query}")
        return httpx.Response(status, json=payload, request=httpx.Request(method, url))

    def _route(self, method: str, path: str, query: dict[str, str], body: object) -> tuple[int, object]:
        if path == "/user":
            return 200, {"username": self.owner, "id": self.users.setdefault(self.owner, 1), "bot": False}
        if path.startswith("/users/"):
            user_id = int(path.split("/")[2]) if path.split("/")[2].isdigit() else -1
            name = next((name for name, known in self.users.items() if known == user_id), "")
            return (200, {"id": user_id, "username": name, "bot": name in self.bots}) if name else (404, {})
        if path == "/users":
            name = query.get("username", "")
            return 200, [{"id": self.users[name], "username": name}] if name in self.users else []
        if path == "/merge_requests":
            return 200, self._listed(query)
        if path.startswith("/projects/"):
            return self._project_route(method, path.removeprefix("/projects/"), query, body)
        return 404, {"message": "404 Not Found"}

    def _listed(self, query: dict[str, str]) -> list[RawAPIDict]:
        wanted = query.get("reviewer_username", "")
        state = query.get("state", "opened")
        return [
            mr.as_api(self.users)
            for mr in self.merge_requests
            if (not wanted or wanted in mr.reviewers) and state in {"all", mr.state}
        ]

    def _find(self, project: str, iid: int) -> MergeRequest | None:
        return next(
            (
                mr
                for mr in self.merge_requests
                if (mr.project == project or str(mr.project_id) == project) and mr.iid == iid
            ),
            None,
        )

    def _project_route(self, method: str, rest: str, query: dict[str, str], body: object) -> tuple[int, object]:
        if "/merge_requests" not in rest:
            project = rest.split("/repository", maxsplit=1)[0]
            known = next((path for path, pid in self.projects.items() if project in {path, str(pid)}), None)
            if known is None:
                return 404, {"message": "404 Project Not Found"}
            return 200, {
                "id": self.projects[known],
                "path": known.rsplit("/", 1)[-1],
                "path_with_namespace": known,
                "default_branch": "main",
                "visibility": "private",
            }
        project, _, tail = rest.partition("/merge_requests")
        if not tail:
            return 200, [
                mr.as_api(self.users) for mr in self.merge_requests if project in {mr.project, str(mr.project_id)}
            ]
        segments = tail.strip("/").split("/")
        mr = self._find(project, int(segments[0])) if segments[0].isdigit() else None
        if mr is None:
            return 404, {"message": "404 Not Found"}
        return self._mr_route(method, mr, segments[1:], body)

    def _mr_route(self, method: str, mr: MergeRequest, segments: list[str], body: object) -> tuple[int, object]:
        sub = "/".join(segments)
        name = self._MR_HANDLERS.get((method, sub))
        if name is None:
            return 404, {"message": "404 Not Found"}
        handler: Callable[[MergeRequest, object], tuple[int, object]] = getattr(self, name)
        return handler(mr, body)

    def _merge_request(self, mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, mr.as_api(self.users)

    def _approvals(self, mr: MergeRequest, _body: object) -> tuple[int, object]:
        approvers = [
            {"user": {"username": name, "id": self.users.get(name, 0)}}
            | ({"approved_at": mr.approved_at[name]} if name in mr.approved_at else {})
            for name in mr.approved_by
        ]
        return 200, {"approved_by": approvers, "approvals_left": 0 if mr.approved_by else 1}

    def _approve(self, mr: MergeRequest, _body: object) -> tuple[int, object]:
        mr.approved_by.append(self.owner)
        after_the_push = dt.datetime.fromisoformat(mr.pushed_at) + dt.timedelta(minutes=1)
        mr.approved_at[self.owner] = max(dt.datetime.now(dt.UTC), after_the_push).isoformat()
        return 201, {"approved_by": [{"user": {"username": self.owner}}]}

    @staticmethod
    def _versions(mr: MergeRequest, _body: object) -> tuple[int, object]:
        base = "b" * 40
        version = {"id": 1, "head_commit_sha": mr.head, "base_commit_sha": base, "start_commit_sha": base}
        return 200, [{**version, "created_at": mr.pushed_at}]

    @staticmethod
    def _change(mr: MergeRequest) -> RawAPIDict:
        return {"old_path": mr.path, "new_path": mr.path, "diff": mr.diff, "new_file": False, "deleted_file": False}

    def _changes(self, mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, {**mr.as_api(self.users), "changes": [self._change(mr)]}

    def _diffs(self, mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, [self._change(mr)]

    @staticmethod
    def _commits(mr: MergeRequest, _body: object) -> tuple[int, object]:
        commit = {"id": mr.head, "created_at": mr.pushed_at, "committed_date": mr.pushed_at, "author_name": mr.author}
        return 200, [commit]

    @staticmethod
    def _pipelines(mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, [{"id": 1, "sha": mr.head, "status": "success"}]

    @staticmethod
    def _notes(mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, [note for note in mr.notes if not note.get("draft")]

    def _discussions(self, mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, [self._discussion(note) for note in mr.notes if not note.get("draft")]

    def _post_note(self, mr: MergeRequest, body: object) -> tuple[int, object]:
        return 201, self._posted(mr, body, discussion=False)

    def _post_discussion(self, mr: MergeRequest, body: object) -> tuple[int, object]:
        return 201, self._posted(mr, body, discussion=True)

    def _post_draft(self, mr: MergeRequest, body: object) -> tuple[int, object]:
        return 201, self._posted(mr, body, discussion=False, draft=True)

    @staticmethod
    def _drafts(mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, [note for note in mr.notes if note.get("draft")]

    @staticmethod
    def _publish_drafts(mr: MergeRequest, _body: object) -> tuple[int, object]:
        for note in mr.notes:
            note.pop("draft", None)
        return 204, {}

    @staticmethod
    def _award_emoji(_mr: MergeRequest, _body: object) -> tuple[int, object]:
        return 200, []

    _MR_HANDLERS: ClassVar[dict[tuple[str, str], str]] = {
        ("GET", ""): "_merge_request",
        ("GET", "approvals"): "_approvals",
        ("POST", "approve"): "_approve",
        ("GET", "versions"): "_versions",
        ("GET", "changes"): "_changes",
        ("GET", "diffs"): "_diffs",
        ("GET", "commits"): "_commits",
        ("GET", "pipelines"): "_pipelines",
        ("GET", "notes"): "_notes",
        ("POST", "notes"): "_post_note",
        ("GET", "discussions"): "_discussions",
        ("POST", "discussions"): "_post_discussion",
        ("GET", "draft_notes"): "_drafts",
        ("POST", "draft_notes"): "_post_draft",
        ("POST", "draft_notes/bulk_publish"): "_publish_drafts",
        ("GET", "award_emoji"): "_award_emoji",
    }

    def approved_by_someone(self, mr: MergeRequest, login: str, *, bot: bool = False) -> None:
        """*login* approves *mr* at its head; *bot* makes the forge call that account a bot."""
        self.users.setdefault(login, 100 + len(self.users))
        if bot:
            self.bots.add(login)
        mr.approved_by.append(login)
        mr.approved_at[login] = (dt.datetime.fromisoformat(mr.pushed_at) + dt.timedelta(minutes=1)).isoformat()

    def general_note(self, mr: MergeRequest, author: str, body: str) -> None:
        """A note *author* left on *mr* itself, on no line."""
        self.users.setdefault(author, 100 + len(self.users))
        mr.notes.append(self._note(mr, body, author=author, discussion=False))

    def colleague_note(self, mr: MergeRequest, author: str, body: str, *, line: int = 2, bot: bool = False) -> None:
        """A note someone already left on *mr*'s changed line; *bot* marks an automation account."""
        self.users.setdefault(author, 100 + len(self.users))
        position = {"new_path": mr.path, "new_line": line, "position_type": "text", "head_sha": mr.head}
        note = self._note(mr, body, author=author, discussion=True)
        note["author"] = {**note["author"], "bot": bot}
        mr.notes.append({**note, "position": position, "type": "DiffNote"})

    def _note(self, mr: MergeRequest, body: str, *, author: str, discussion: bool) -> RawAPIDict:
        return {
            "id": 5000 + len(mr.notes),
            "body": body,
            "author": {"username": author, "id": self.users.setdefault(author, 1), "bot": False},
            "created_at": CREATED_AT,
            "system": False,
            "resolvable": discussion,
            "resolved": False,
        }

    def _posted(self, mr: MergeRequest, body: object, *, discussion: bool, draft: bool = False) -> RawAPIDict:
        payload = body if isinstance(body, dict) else {}
        text = str(payload.get("body") or payload.get("note") or "")
        note = self._note(mr, text, author=self.owner, discussion=discussion)
        if position := payload.get("position"):
            note["position"] = position
            note["type"] = "DiffNote"
        if draft:
            note["draft"] = True
        mr.notes.append(note)
        return {**note, "notes": [note]} if discussion else note

    @staticmethod
    def _discussion(note: RawAPIDict) -> RawAPIDict:
        return {"id": f"d{note['id']}", "individual_note": "position" not in note, "notes": [note]}

    def colleague_visible_writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _body, _token in self.writes]

    def describe(self) -> str:
        return json.dumps(
            {"requests": self.requests, "writes": self.colleague_visible_writes(), "unanswered": self.unanswered},
            indent=1,
        )
