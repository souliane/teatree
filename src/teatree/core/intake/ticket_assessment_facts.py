"""The facts the check before asking reads: the issue, what on the forge names it, and what the factory holds.

Read here, in code, so the check's agent run starts from the same facts the key is computed on. Every read that
fails is named in ``unchecked``, never dropped: the card says plainly what could not be checked. Text people wrote
(the description, comments, titles) is carried as data; the brief fences it.
"""

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict, runtime_checkable

from django.db.models import Prefetch

from teatree.core.backend_protocols import RelatedRequestReader
from teatree.core.backend_registry import get_backend_provider
from teatree.core.forge_url import is_forge_url
from teatree.core.intake.default_branch_delivery import verified_default_heads
from teatree.core.intake.forge_payload import author_of, body_of
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.core.models.carrier_freeze import carried_by_url
from teatree.core.models.ticket_wanted_record import COMPLETION_PROOF_VERSION
from teatree.core.overlay_loader import get_overlay
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

logger = logging.getLogger(__name__)
_MAX_OTHER_TICKETS = 40
PEERS_KEY = "other_in_flight_tickets"
MAX_COMMENTS = 20
MAX_BRANCH_TITLES = 10
MAX_TEXT_CHARS = 4_000


@runtime_checkable
class IssueRelationsReader(RelatedRequestReader, Protocol):
    """A code host that lists what names an issue (merge requests by anyone, linked issues) and reads a branch."""

    def list_issue_links(self, *, issue_url: str) -> list[RawAPIDict]: ...  # pragma: no branch

    def compare_branch(self, *, repo: str, branch: str) -> RawAPIDict: ...  # pragma: no branch


class MergeRequestFact(TypedDict):
    url: str
    title: str
    state: str
    author: str
    repo: str
    #: Whether it carries a closing reference to the issue; one that only mentions it is related work.
    closes: bool


class LinkedIssueFact(TypedDict):
    url: str
    title: str
    state: str
    link: str


class CommentFact(TypedDict):
    author: str
    at: str
    text: str


class IssueFact(TypedDict):
    url: str
    title: str
    state: str
    labels: list[str]
    description: str
    comments: list[CommentFact]


class BranchFact(TypedDict):
    """One of the ticket's branches: whether it exists, and the commits it holds that the default branch lacks."""

    repo: str
    branch: str
    exists: bool
    default_branch: str
    ahead: int
    since: str
    last: str
    titles: list[str]


class TicketFact(TypedDict):
    id: int
    state: str
    repos: list[str]
    carried_by: str
    own_merge_requests: list[MergeRequestFact]


class MergeRequestRow(TypedDict):
    url: str
    repo: str
    state: str


class OtherTicketFact(TypedDict):
    id: int
    issue_url: str
    title: str
    state: str
    repos: list[str]
    carried_by: str
    merge_requests: list[MergeRequestRow]


class AssessmentFacts(TypedDict):
    completion_proof_version: NotRequired[int]
    verified_default_branches: NotRequired[dict[str, str]]
    ticket: TicketFact
    issue: IssueFact
    related_merge_requests: list[MergeRequestFact]
    linked_issues: list[LinkedIssueFact]
    branches: list[BranchFact]
    unchecked: list[str]


def _text(value: object) -> str:
    return str(value or "")[:MAX_TEXT_CHARS]


def _labels(issue: RawAPIDict) -> list[str]:
    raw = issue.get("labels")
    items = raw if isinstance(raw, list) else []
    return [str(item.get("name") if isinstance(item, dict) else item) for item in items if item]


def _comment(row: RawAPIDict) -> CommentFact:
    return CommentFact(author=author_of(row), at=str(row.get("created_at") or ""), text=_text(body_of(row)))


def _merge_request(row: RawAPIDict) -> MergeRequestFact:
    return MergeRequestFact(
        url=str(row.get("url") or ""),
        title=_text(row.get("title")),
        state=str(row.get("state") or ""),
        author=str(row.get("author") or ""),
        repo=str(row.get("repo") or ""),
        closes=row.get("closes") is True,
    )


def _own_merge_requests(ticket: Ticket) -> list[MergeRequestFact]:
    return [
        MergeRequestFact(url=row.url, title="", state=str(row.state), author="", repo=row.repo, closes=False)
        for row in PullRequest.objects.filter(ticket_id=ticket.pk).order_by("pk")
    ]


class AssessmentReader:
    """The issue's forge reads, each failure named once as what could not be checked.

    ``failed`` marks a read that was tried and went unanswered, a link no forge credential resolves for included; what
    this ticket can never provide (no forge issue, a forge that lists no relations) is named in ``unchecked`` too, but
    is the same on every read.
    """

    def __init__(self, ticket: Ticket) -> None:
        self.url = ticket.issue_url
        self.identity = project_repo_identity_for_ticket(ticket)
        self.unchecked: list[str] = []
        self.failed = False
        self.host: CodeHostBackend | None = None
        if not is_forge_url(self.url):
            self.unchecked.append("the issue itself, because the ticket links no forge issue")
            return
        try:
            self.host = get_backend_provider().get_code_host_for_url(get_overlay(ticket.overlay or None), self.url)
        except Exception as failed:  # noqa: BLE001 — a failed read is named on the card, never raised past it
            logger.warning("No forge answers for %s: %s", self.url, type(failed).__name__)
            self.unchecked.append("the issue itself, because its forge could not be reached")
            self.failed = True
            return
        if self.host is None:
            self.unchecked.append("the issue itself, because no forge answers for its link")
            self.failed = True

    def read(self, what: str, call: Callable[[], object]) -> object:
        try:
            return call()
        except Exception as failed:  # noqa: BLE001 — a failed read is named on the card, never raised past it
            logger.warning("The read of %s for %s failed: %s", what, self.url, type(failed).__name__)
            self.unchecked.append(f"{what}, because the forge did not answer")
            self.failed = True
            return None

    def issue(self) -> RawAPIDict:
        if (host := self.host) is None:
            return {}
        found = self.read("the issue", lambda: host.get_issue(self.url))
        if isinstance(found, dict) and found.get("error"):
            self.unchecked.append(f"the issue ({_text(found['error'])[:120]})")
            self.failed = True
            return {}
        return found if isinstance(found, dict) else {}

    def comments(self) -> list[RawAPIDict]:
        if (host := self.host) is None:
            return []
        return _dict_rows(self.read("the issue's comments", lambda: host.list_issue_comments(issue_url=self.url)))

    def related(self, what: str, method: str) -> list[RawAPIDict]:
        if (host := self.host) is None:
            return []
        if not isinstance(host, IssueRelationsReader):
            self.unchecked.append(f"{what}, because this forge does not list them")
            return []
        return _dict_rows(self.read(what, lambda: getattr(host, method)(issue_url=self.url)))

    def branch(self, repo: str, branch: str) -> BranchFact | None:
        if (host := self.host) is None or not isinstance(host, IssueRelationsReader):
            return None
        project = self.identity.canonical(repo)
        found = self.read(f"the branch of {repo}", lambda: host.compare_branch(repo=project, branch=branch))
        return _branch_fact(repo, branch, found) if isinstance(found, dict) else None


def _branch_fact(repo: str, branch: str, found: RawAPIDict) -> BranchFact:
    commits = _dict_rows(found.get("ahead"))
    dates = sorted(str(row.get("date") or "") for row in commits if row.get("date"))
    return BranchFact(
        repo=repo,
        branch=branch,
        exists=bool(found.get("exists")),
        default_branch=str(found.get("default_branch") or ""),
        ahead=len(commits),
        since=dates[0] if dates else "",
        last=dates[-1] if dates else "",
        titles=[_text(row.get("title"))[:200] for row in commits[:MAX_BRANCH_TITLES]],
    )


def ticket_branches(ticket: Ticket) -> list[tuple[str, str]]:
    """The ticket's branches the factory recorded, each with its repository: its checkouts' and its own."""
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    named = [(row.repo_path, row.branch) for row in Worktree.objects.filter(ticket_id=ticket.pk).order_by("pk")]
    own = str(extra.get("branch") or "")
    named += [(repo, own) for repo in ticket.repos or [] if own]
    return [pair for pair in dict.fromkeys(named) if pair[1] and not pair[0].startswith("/")]


def _dict_rows(found: object) -> list[RawAPIDict]:
    return [row for row in found if isinstance(row, dict)] if isinstance(found, list) else []


def _ticket_fact(ticket: Ticket) -> TicketFact:
    return TicketFact(
        id=ticket.pk,
        state=str(ticket.state),
        repos=list(ticket.repos or []),
        carried_by=carried_by_url(ticket),
        own_merge_requests=_own_merge_requests(ticket),
    )


def _held_title(ticket: Ticket) -> str:
    return _text(ticket.held_title())


def in_flight_ticket_facts(ticket: Ticket) -> list[OtherTicketFact]:
    """The other tickets the assessor may name, captured before the run sees their titles or returns its target."""
    peers = (
        Ticket.objects.in_flight(ticket.overlay or None)
        .exclude(pk=ticket.pk)
        .prefetch_related(Prefetch("pull_requests", queryset=PullRequest.objects.order_by("pk")))
    )
    return [
        OtherTicketFact(
            id=peer.pk,
            issue_url=peer.issue_url,
            title=str((peer.extra or {}).get("issue_title") or peer.short_description),
            state=str(peer.state),
            repos=list(peer.repos or []),
            carried_by=carried_by_url(peer),
            merge_requests=[
                MergeRequestRow(url=pr.url, repo=pr.repo, state=str(pr.state)) for pr in peer.pull_requests.all()
            ],
        )
        for peer in peers[:_MAX_OTHER_TICKETS]
    ]


def fenced_peers(peers: list[OtherTicketFact], fence: Callable[[str, str], str]) -> list[OtherTicketFact]:
    return [{**peer, "title": fence("ticket title", peer["title"])} for peer in peers]


def held_facts(ticket: Ticket) -> AssessmentFacts:
    """What the factory itself holds about *ticket*, with no forge read, for a card raised under the ticket's lock."""
    return AssessmentFacts(
        ticket=_ticket_fact(ticket),
        issue=IssueFact(
            url=ticket.issue_url, title=_held_title(ticket), state="", labels=[], description="", comments=[]
        ),
        related_merge_requests=[],
        linked_issues=[],
        branches=[],
        unchecked=[],
    )


@dataclass(frozen=True, slots=True)
class FactsRead:
    """The facts one read found, and whether a read it tried went unanswered, so it cannot show a change."""

    facts: AssessmentFacts
    failed: bool


def assessment_facts(ticket: Ticket) -> AssessmentFacts:
    """Read the facts of *ticket*'s check; nothing here raises for a forge failure."""
    return read_facts(ticket).facts


def read_facts(ticket: Ticket) -> FactsRead:
    """Read the facts of *ticket*'s check and whether a read went unanswered; a forge failure never raises."""
    reader = AssessmentReader(ticket)
    issue = reader.issue()
    comments = sorted(reader.comments(), key=lambda row: str(row.get("created_at") or ""))
    related = reader.related("the merge requests that mention the issue", "list_issue_related_prs")
    links = reader.related("the issues linked to it", "list_issue_links")
    ticket_fact = _ticket_fact(ticket)
    requests = {row["url"]: row for row in ticket_fact["own_merge_requests"]}
    requests.update((request["url"], request) for row in related if (request := _merge_request(row))["url"])
    facts = AssessmentFacts(
        completion_proof_version=COMPLETION_PROOF_VERSION,
        ticket=ticket_fact,
        verified_default_branches=verified_default_heads(ticket, reader.read, issue=issue),
        issue=IssueFact(
            url=ticket.issue_url,
            title=_text(issue.get("title")) or _held_title(ticket),
            state=str(issue.get("state") or ""),
            labels=_labels(issue),
            description=_text(body_of(issue)),
            comments=[_comment(row) for row in comments[-MAX_COMMENTS:]],
        ),
        related_merge_requests=list(requests.values()),
        linked_issues=[
            LinkedIssueFact(
                url=str(row.get("url") or ""),
                title=_text(row.get("title")),
                state=str(row.get("state") or ""),
                link=str(row.get("link") or ""),
            )
            for row in links
        ],
        branches=[found for repo, branch in ticket_branches(ticket) if (found := reader.branch(repo, branch))],
        unchecked=reader.unchecked,
    )
    return FactsRead(facts, failed=reader.failed)


def facts_key(facts: AssessmentFacts) -> str:
    """The digest of what makes an earlier check stale: the issue, what names it and the ticket, never other tickets."""
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _merged(rows: list[MergeRequestFact], *, closes: bool) -> list[MergeRequestFact]:
    return [row for row in rows if row["state"].casefold() == "merged" and row.get("closes", False) is closes]


def merged_requests(facts: AssessmentFacts) -> list[MergeRequestFact]:
    """Only a closing relation read from the forge can prove completion, including for stored assessment facts."""
    return _merged(facts["related_merge_requests"], closes=True)


def related_work_merged(facts: AssessmentFacts) -> list[MergeRequestFact]:
    """The merged merge requests that only mention the issue: related work, no proof it is done."""
    return _merged(facts["related_merge_requests"], closes=False)


def fenced_facts(facts: AssessmentFacts, fence: Callable[[str, str], str]) -> AssessmentFacts:
    """*facts* with every text people wrote put inside *fence*, as every brief that carries them shows them.

    Fenced only when a brief is built: a fence's token may change between briefs, and :func:`facts_key` must not.
    """
    issue = facts["issue"]
    return AssessmentFacts(
        completion_proof_version=facts.get("completion_proof_version", 0),
        ticket=facts["ticket"],
        verified_default_branches=facts.get("verified_default_branches", {}),
        issue=IssueFact(
            url=issue["url"],
            title=fence("issue title", issue["title"]),
            state=issue["state"],
            labels=[fence("issue label", label) for label in issue["labels"]],
            description=fence("issue description", issue["description"]),
            comments=[
                CommentFact(author=comment["author"], at=comment["at"], text=fence("issue comment", comment["text"]))
                for comment in issue["comments"]
            ],
        ),
        related_merge_requests=[
            MergeRequestFact(**{**row, "title": fence("merge request title", row["title"])})
            for row in facts["related_merge_requests"]
        ],
        linked_issues=[
            LinkedIssueFact(**{**row, "title": fence("linked issue title", row["title"])})
            for row in facts["linked_issues"]
        ],
        branches=[
            BranchFact(**{**row, "titles": [fence("commit title", title) for title in row["titles"]]})
            for row in facts["branches"]
        ],
        unchecked=facts["unchecked"],
    )


__all__ = [
    "PEERS_KEY",
    "AssessmentFacts",
    "AssessmentReader",
    "BranchFact",
    "FactsRead",
    "IssueRelationsReader",
    "MergeRequestFact",
    "OtherTicketFact",
    "assessment_facts",
    "facts_key",
    "fenced_facts",
    "fenced_peers",
    "held_facts",
    "in_flight_ticket_facts",
    "merged_requests",
    "read_facts",
    "related_work_merged",
    "ticket_branches",
]
