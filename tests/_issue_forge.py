"""A forge that answers the reads the check before asking makes about one issue, and nothing else."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from unittest.mock import patch

from teatree.core.intake.ticket_assessment import record_checked_verdict
from teatree.core.intake.ticket_assessment_facts import held_facts
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_wanted_record import WantedVerdict


@dataclass
class IssueForge:
    """The issue, its comments, what names it; a read named in *fails* raises as a forge outage would."""

    title: str = "Fix the login page"
    state: str = "opened"
    description: str = "The login form rejects valid email addresses."
    labels: list[str] = field(default_factory=list)
    comments: list[dict[str, object]] = field(default_factory=list)
    related: list[dict[str, object]] = field(default_factory=list)
    links: list[dict[str, object]] = field(default_factory=list)
    #: Per (repository, branch), the commits it holds that the default branch lacks, as ``(title, date)``.
    branches: dict[tuple[str, str], list[tuple[str, str]]] = field(default_factory=dict)
    fails: set[str] = field(default_factory=set)

    def _read(self, what: str) -> None:
        if what in self.fails:
            msg = f"the forge did not answer the {what} read"
            raise TimeoutError(msg)

    def get_issue(self, issue_url: str) -> dict[str, object]:
        self._read("issue")
        return {
            "web_url": issue_url,
            "title": self.title,
            "state": self.state,
            "labels": list(self.labels),
            "description": self.description,
        }

    def list_issue_comments(self, *, issue_url: str) -> list[dict[str, object]]:
        self._read("comments")
        return list(self.comments)

    def list_issue_related_prs(self, *, issue_url: str) -> list[dict[str, object]]:
        self._read("related")
        return list(self.related)

    def list_issue_links(self, *, issue_url: str) -> list[dict[str, object]]:
        self._read("links")
        return list(self.links)

    def compare_branch(self, *, repo: str, branch: str) -> dict[str, object]:
        self._read("branch")
        commits = self.branches.get((repo, branch))
        ahead = [{"title": title, "date": date} for title, date in commits or []]
        return {"exists": commits is not None, "default_branch": "main", "ahead": ahead}


def merge_request(url: str, *, state: str, author: str, repo: str, **fields: object) -> dict[str, object]:
    """A merge request naming the issue; ``closes=True`` when it carries a closing reference to it."""
    return {
        "url": url,
        "title": "Fix the email check",
        "state": state,
        "author": author,
        "merged_at": "",
        "target_branch": "main",
        "repo": repo,
        "closes": False,
        **fields,
    }


@contextmanager
def answering(forge: IssueForge) -> Iterator[IssueForge]:
    """Every code host lookup answers with *forge*, so no read leaves the test."""
    with patch("teatree.backends.loader.get_code_host_for_url", return_value=forge):
        yield forge


def record_closing_verdict(ticket: Ticket, verdict: WantedVerdict) -> WantedVerdict:
    facts = held_facts(ticket)
    facts["related_merge_requests"] = [
        {
            "url": "https://gitlab.com/team/work/-/merge_requests/8",
            "state": "merged",
            "title": "",
            "repo": "team/work",
            "author": "reviewer",
            "closes": True,
        }
    ]
    return record_checked_verdict(ticket, verdict, facts, [])
