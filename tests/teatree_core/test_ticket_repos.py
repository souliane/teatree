"""The repositories a ticket works on are the ones named for it, never the project its issue is filed in."""

from django.test import TestCase

from teatree.core.intake.ticket_repos import (
    Claim,
    TicketRepos,
    checkout_claim,
    record_ticket_repos,
    requested_repo_names,
)
from teatree.core.models import Ticket, Worktree
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.overlays.review import ReviewHooks
from tests._overlay_hooks import bind_hooks

BACKEND_ISSUE = "https://github.com/acme/backend/issues/7"


class _Paths(ReviewHooks):
    def repo_project_paths(self) -> dict[str, str]:
        return {"backend": "acme/backend", "frontend": "acme/frontend"}


class _Overlay(MetadataHooks, _Paths):
    def get_workspace_repos(self) -> list[str]:
        return ["backend", "frontend"]


class _Hinting(MetadataHooks):
    def get_issue_repos(self, issue_url: str) -> list[str]:
        del issue_url
        return ["frontend", "", "frontend"]


def test_an_issue_filed_in_a_declared_repository_names_no_repository_by_itself() -> None:
    assert requested_repo_names(_Overlay(), BACKEND_ISSUE, "") == []


def test_the_repos_the_caller_names_win_and_lose_their_branch_suffix() -> None:
    assert requested_repo_names(_Overlay(), BACKEND_ISSUE, " backend:fix/x , frontend ") == ["backend", "frontend"]


def test_the_overlay_hint_names_the_repos_when_the_caller_names_none() -> None:
    overlay = _Overlay()
    bind_hooks(overlay, _Hinting())

    assert requested_repo_names(overlay, BACKEND_ISSUE, "") == ["frontend"]


class TestTheRecordedRepositories(TestCase):
    def _ticket(self, number: int = 7, project: str = "acme/tracker") -> Ticket:
        return Ticket.objects.create(issue_url=f"https://github.com/{project}/issues/{number}")

    def test_the_first_names_are_the_decision_and_a_later_one_keeps_its_reason(self) -> None:
        ticket = self._ticket()

        first = record_ticket_repos(ticket, ["acme/backend"])
        again = record_ticket_repos(ticket, ["acme/backend", "acme/frontend"], reason="the form lives there")

        stored = Ticket.objects.get(pk=ticket.pk)
        assert (first, again) == (["acme/backend"], ["acme/frontend"])
        assert stored.repos == ["acme/backend", "acme/frontend"]
        assert stored.extra["repo_expansions"] == [{"repos": ["acme/frontend"], "reason": "the form lives there"}]

    def test_a_repeat_decision_stores_a_mixed_legacy_record_without_its_blank_names(self) -> None:
        ticket = self._ticket()
        Ticket.objects.filter(pk=ticket.pk).update(repos=["", " acme/backend ", "  "])
        ticket.refresh_from_db()

        added = record_ticket_repos(ticket, ["acme/backend"])

        assert added == []
        assert Ticket.objects.get(pk=ticket.pk).repos == ["acme/backend"]
        assert ticket.repos == ["acme/backend"]
        assert "repo_expansions" not in Ticket.objects.get(pk=ticket.pk).extra

    def test_the_projects_come_from_the_names_and_the_rows_and_never_from_the_issue(self) -> None:
        ticket = self._ticket()
        record_ticket_repos(ticket, ["acme/backend"])
        Worktree.objects.create(ticket=ticket, repo_path="acme/frontend", branch="7-form")

        repos = TicketRepos.of(ticket)

        assert repos.projects == ("acme/backend", "acme/frontend")
        assert repos.includes("acme/backend")
        assert not repos.includes("acme/tracker")

    def test_a_ticket_with_no_names_has_no_projects(self) -> None:
        repos = TicketRepos.of(self._ticket())

        assert (repos.decided, repos.projects) == (False, ())

    def test_a_checkout_goes_to_the_ticket_that_names_its_repository_among_those_with_the_same_number(self) -> None:
        tracked = self._ticket()
        owner = self._ticket(project="acme/backend")
        record_ticket_repos(owner, ["acme/backend"])

        claims = [checkout_claim(ticket, repo="acme/backend", branch="7-fix") for ticket in (tracked, owner)]

        assert claims == [Claim.RIVAL, Claim.OWN]

    def test_a_checkout_two_tickets_with_the_same_number_could_own_is_contested(self) -> None:
        tracked = self._ticket()
        self._ticket(project="acme/backend")

        assert checkout_claim(tracked, repo="acme/backend", branch="7-fix") is Claim.CONTESTED

    def test_the_only_ticket_with_its_number_owns_a_checkout_of_any_repository(self) -> None:
        assert checkout_claim(self._ticket(), repo="acme/backend", branch="7-fix") is Claim.OWN
