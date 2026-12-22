"""A merge request opened by hand has no PullRequest row; the CLEAR at the reviewed head still names it."""

from django.test import TestCase

from teatree.core.models import MergeClear, PullRequest, Ticket
from teatree.core.review.nit_publish import pr_url_for_nits

_SLUG = "example-group/tooling/example-factory"
_HEAD = "b" * 40
_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/7"


def _clear(ticket: Ticket, *, pr_id: int = 7, slug: str = _SLUG) -> None:
    MergeClear.objects.create(
        ticket=ticket,
        pr_id=pr_id,
        slug=slug,
        host_kind="gitlab",
        reviewed_sha=_HEAD,
        reviewer_identity="cold-reviewer-independent",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )


class TestTheUrlOfAMergeRequestOpenedByHand(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=f"https://gitlab.com/{_SLUG}/-/work_items/698")

    def test_the_clear_at_the_head_names_the_merge_request_when_no_row_was_recorded(self) -> None:
        _clear(self.ticket)

        assert pr_url_for_nits(self.ticket, _HEAD) == _URL

    def test_a_recorded_row_wins_over_the_built_url(self) -> None:
        _clear(self.ticket)
        recorded = f"https://gitlab.com/{_SLUG}/-/merge_requests/7"
        PullRequest.objects.record_opened(ticket=self.ticket, url=recorded)

        assert pr_url_for_nits(self.ticket, _HEAD) == recorded

    def test_two_merge_requests_cleared_at_one_head_stay_unattributed(self) -> None:
        _clear(self.ticket)
        _clear(self.ticket, pr_id=8)

        assert pr_url_for_nits(self.ticket, _HEAD) == ""

    def test_the_one_open_merge_request_is_named_beside_a_merged_one(self) -> None:
        PullRequest.objects.record_opened(ticket=self.ticket, url=_URL)
        PullRequest.objects.filter(url=_URL).update(state=PullRequest.State.MERGED)
        open_url = f"https://gitlab.com/{_SLUG}/-/merge_requests/8"
        PullRequest.objects.record_opened(ticket=self.ticket, url=open_url)

        assert pr_url_for_nits(self.ticket, _HEAD) == open_url

    def test_two_open_merge_requests_stay_unattributed(self) -> None:
        PullRequest.objects.record_opened(ticket=self.ticket, url=_URL)
        PullRequest.objects.record_opened(ticket=self.ticket, url=f"https://gitlab.com/{_SLUG}/-/merge_requests/8")

        assert pr_url_for_nits(self.ticket, _HEAD) == ""

    def test_a_clear_whose_slug_is_not_a_repository_names_nothing(self) -> None:
        _clear(self.ticket, slug="fix/foo")

        assert pr_url_for_nits(self.ticket, _HEAD) == ""
