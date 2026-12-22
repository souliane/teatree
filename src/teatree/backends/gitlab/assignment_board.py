"""One complete GitLab assignment listing for an overlay."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from django.db import transaction

from teatree.core.intake.board_revision import BoardPublication, reserve_intake_revision
from teatree.core.intake.factory_admission import assigned_alone_to, assignee_handles
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.intake.queue_order import issue_due_date_fields, issue_order_fields
from teatree.core.models import Ticket
from teatree.types import BOARD_RANK_KEY, RawAPIDict
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.url_slug import GitLabIssuePath, repo_namespaced_key

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.backends.gitlab import GitLabCodeHost
    from teatree.backends.gitlab.api import GitLabAPI
    from teatree.core.models.types import TicketExtra


@dataclass(frozen=True, slots=True)
class GitLabIssueScope:
    root: str
    overlay: str

    @classmethod
    def from_client(cls, client: "GitLabAPI", overlay: str) -> "GitLabIssueScope":
        return cls(client.base_url.removesuffix("/api/v4"), overlay)

    def tickets(self) -> "QuerySet[Ticket]":
        return Ticket.objects.filter(overlay=self.overlay, issue_url__istartswith=f"{self.root}/")

    def ref(self, url: str) -> tuple[str, int] | None:
        if not url.casefold().startswith(f"{self.root.casefold()}/"):
            return None
        parsed = urlsplit(url[len(self.root) :])
        if parsed.query or parsed.fragment or not (parts := GitLabIssuePath.parse(parsed.path)):
            return None
        project, number = parts
        slug = canonical_project_path(project)
        if not slug or not number.isascii() or not number.isdecimal() or number[0] == "0":
            return None
        return slug, int(number)

    def payload_ref(self, issue: RawAPIDict, *, url: str) -> tuple[str, int] | None:
        if (ref := self.ref(url)) is None:
            return None
        iid = issue.get("iid", ref[1])
        return ref if type(iid) is int and iid == ref[1] else None


@dataclass(frozen=True, slots=True)
class Assignment:
    url: str
    issue: RawAPIDict
    fields: "TicketExtra"


@dataclass(frozen=True, slots=True)
class AssignmentSnapshot:
    assignments: dict[str, Assignment]
    revision: int


class SupersededAssignmentSnapshotError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _BoardIssue:
    key: str
    url: str
    assignees: frozenset[str]
    dates: "TicketExtra"

    @classmethod
    def read(cls, scope: GitLabIssueScope, project: str, issue: RawAPIDict) -> "_BoardIssue":
        url = web_url_of(issue) if isinstance(issue, dict) else ""
        ref = scope.payload_ref(issue, url=url)
        if ref is None or ref[0] != project:
            msg = "Assigned issue URL is unreadable or outside its queried project"
            raise ValueError(msg)
        assignees = frozenset(name.casefold() for name in assignee_handles(issue))
        if not isinstance(issue.get("assignees"), list) or not assignees or "" in assignees:
            msg = f"Assigned issue has an unreadable assignee list for {project}#{ref[1]}"
            raise ValueError(msg)
        if issue.get("state") == "closed":
            msg = f"Inconsistent issue facts for {project}#{ref[1]}"
            raise ValueError(msg)
        return cls(repo_namespaced_key(url).casefold(), url, assignees, issue_due_date_fields(issue))


@dataclass(frozen=True, slots=True)
class AssignmentBoard:
    scope: GitLabIssueScope
    projects: tuple[str, ...]

    @classmethod
    def for_projects(cls, scope: GitLabIssueScope, projects: tuple[str, ...]) -> "AssignmentBoard":
        slugs = tuple(dict.fromkeys(canonical_project_path(slug) for slug in projects))
        if not slugs or "" in slugs:
            msg = "GitLab assignment listing requires a repository scope"
            raise ValueError(msg)
        return cls(scope, slugs)

    def includes(self, url: str) -> bool:
        ref = self.scope.ref(url)
        return ref is not None and ref[0] in self.projects

    @contextmanager
    def read(self, host: "GitLabCodeHost", identities: tuple[str, ...]) -> Generator[AssignmentSnapshot]:
        names = {identity.casefold(): identity for identity in identities}
        if not names or "" in names:
            msg = "No factory identity is configured for the assignment listing"
            raise ValueError(msg)
        revision = reserve_intake_revision(self.scope.overlay)
        assignments: dict[str, Assignment] = {}
        for project in self.projects:
            assignments.update(self._read_project(host, project, names))
        with transaction.atomic():
            publication = BoardPublication.lock(self.scope.overlay)
            if not publication.advance(revision):
                msg = "A newer GitLab assignment snapshot was verified"
                raise SupersededAssignmentSnapshotError(msg)
            yield AssignmentSnapshot(assignments, revision)

    def _read_project(self, host: "GitLabCodeHost", project: str, names: dict[str, str]) -> dict[str, Assignment]:
        rows: dict[str, _BoardIssue] = {}
        assignments: dict[str, Assignment] = {}
        listed = host.client.list_assigned_board_issues(project)
        if not isinstance(listed, list):
            msg = "GitLab board response must be a list"
            raise TypeError(msg)
        for rank, issue in enumerate(listed):
            row = _BoardIssue.read(self.scope, project, issue)
            if row.key in rows:
                msg = f"Duplicate board position for {row.key}"
                raise ValueError(msg)
            rows[row.key] = row
            if assigned_alone_to(issue, names):
                ranked = {**issue, BOARD_RANK_KEY: rank}
                assignments[row.key] = Assignment(row.url, ranked, issue_order_fields(ranked, require_position=True))
        for name, identity in names.items():
            found = host.list_assigned_issues(assignee=identity, repo_slugs=(project,))
            self._verify_identity(project, name, found, rows)
        return assignments

    def _verify_identity(
        self, project: str, identity: str, found: list[RawAPIDict], rows: dict[str, _BoardIssue]
    ) -> None:
        if not isinstance(found, list):
            msg = "Assigned issues response must be a list"
            raise TypeError(msg)
        expected = {key for key, row in rows.items() if identity in row.assignees}
        for issue in found:
            row = _BoardIssue.read(self.scope, project, issue)
            if row.key not in expected or (row.assignees, row.dates) != (rows[row.key].assignees, rows[row.key].dates):
                msg = f"Inconsistent assignment or due date for {row.key}"
                raise ValueError(msg)
            expected.remove(row.key)
        if expected:
            msg = f"Incomplete assignment listing for {project}"
            raise ValueError(msg)
