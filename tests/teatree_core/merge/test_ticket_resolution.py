"""The tickets tied to one pull request include the reviewer tickets that review it."""

from django.test import TestCase

from teatree.core.merge import ticket_resolution
from teatree.core.merge.ticket_resolution import related_gated_tickets
from teatree.core.models import Ticket

_SLUG = "acme/web"
_ID = 97


def _reviewer(url: str) -> Ticket:
    return Ticket.objects.create(overlay="t3-acme", issue_url=url, role=Ticket.Role.REVIEWER)


class TestRelatedGatedTickets(TestCase):
    def test_a_reviewer_ticket_on_the_pull_request_is_related_whatever_the_case_of_its_slug(self) -> None:
        reviewer = _reviewer(f"https://gitlab.com/{_SLUG}/-/merge_requests/{_ID}")

        assert related_gated_tickets(slug="ACME/Web", pr_id=_ID) == (reviewer,)

    def test_a_reviewer_ticket_on_another_pull_request_is_not_related(self) -> None:
        _reviewer(f"https://gitlab.com/acme/other-repo/-/merge_requests/{_ID}")
        _reviewer(f"https://gitlab.com/{_SLUG}/-/merge_requests/1{_ID}")

        assert related_gated_tickets(slug=_SLUG, pr_id=_ID) == ()

    def test_a_ticket_that_is_not_a_reviewers_is_not_related_by_its_url(self) -> None:
        Ticket.objects.create(overlay="t3-acme", issue_url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{_ID}")

        assert related_gated_tickets(slug=_SLUG, pr_id=_ID) == ()

    def test_the_module_leaves_reading_reviewer_urls_to_the_shared_lookup(self) -> None:
        assert "pr_ref_from_url" not in vars(ticket_resolution)
