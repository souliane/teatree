"""Owner cards for waits that arise outside a parked agent task."""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.live_post_approval import LivePostApproval
from teatree.core.owner_dm.admin_post_contract import card_rule_problems, text_problems
from teatree.core.owner_question_message import render_text
from teatree.core.review.owner_waits import ask_owner_to_approve_post, settle_live_post_wait
from tests._owner_channel import tap_on_slack

PR_URL = "https://github.com/example/repo/pull/12"


def _delivery(url: str = PR_URL) -> None:
    PullRequest.objects.create(
        ticket=Ticket.objects.create(overlay="t3-teatree", short_description="The widget rollout"),
        url=url,
        repo="example/repo",
        iid=url.rsplit("/", 1)[-1],
    )


class TestOwnerWaitCards(TestCase):
    def test_keep_it_draft_applies_to_one_revision_of_the_review(self) -> None:
        _delivery()
        host = MagicMock()
        host.fetch_live_head_sha.side_effect = ("a" * 40, "a" * 40, "b" * 40)
        with patch("teatree.backends.loader.get_code_host_for_url", return_value=host):
            first = ask_owner_to_approve_post(PR_URL, review_url=PR_URL)
            assert first is not None
            assert tap_on_slack(first, "Keep it draft")
            assert ask_owner_to_approve_post(PR_URL, review_url=PR_URL) == first
            second = ask_owner_to_approve_post(PR_URL, review_url=PR_URL)
            assert second is not None
            assert second.pk != first.pk
            assert second.is_pending

    def test_refused_live_post_has_one_owner_card_for_the_review(self) -> None:
        _delivery()
        first = ask_owner_to_approve_post(PR_URL)

        assert first is not None
        assert first.evidence["decision"] == AdminDecision.PUBLIC_POST
        assert first.evidence["subject"] == PR_URL
        assert ask_owner_to_approve_post(PR_URL).pk == first.pk
        assert DeferredQuestion.owner_pending().count() == 1

    def test_either_wait_choice_settles_this_review_without_authorizing_publication(self) -> None:
        _delivery()
        first = ask_owner_to_approve_post(PR_URL)
        assert first is not None
        card = QuestionCard.from_row(first.evidence, first.options_json)
        assert card is not None
        assert card.options
        for index, option in enumerate(card.options):
            with self.subTest(option=option.label):
                review = f"{PR_URL}/reviews/{index + 1}"
                row = ask_owner_to_approve_post(PR_URL, review_url=review)
                assert row is not None
                assert tap_on_slack(row, option.label)
                assert ask_owner_to_approve_post(PR_URL, review_url=review) == row
                assert not LivePostApproval.objects.exists()

    def test_post_card_names_the_separate_approval(self) -> None:
        _delivery("https://github.com/example/repo/pull/13")
        post = ask_owner_to_approve_post("https://github.com/example/repo/pull/13")

        assert post is not None
        post_card = QuestionCard.from_row(post.evidence, post.options_json)
        assert post_card is not None
        assert "separate approval message" in post_card.options[0].description
        assert "not included" in post_card.checked[1]

    def test_answer_without_verified_post_approval_leaves_a_new_wait(self) -> None:
        _delivery()
        first = ask_owner_to_approve_post(PR_URL)
        assert first is not None
        DeferredQuestion.consume(first.pk, answer="Approve separately")

        second = ask_owner_to_approve_post(PR_URL)

        assert second is not None
        assert second.pk != first.pk
        assert list(DeferredQuestion.owner_pending().values_list("pk", flat=True)) == [second.pk]

    def test_full_and_short_review_refs_share_one_post_wait(self) -> None:
        _delivery()
        first = ask_owner_to_approve_post(PR_URL)
        second = ask_owner_to_approve_post("example/repo!12")

        assert first is not None
        assert second is not None
        assert second.pk == first.pk
        settle_live_post_wait("example/repo!12")
        first.refresh_from_db()
        assert first.status == DeferredQuestion.STATUS_DISMISSED

    def test_a_colleagues_merge_request_or_an_unknown_short_ref_raises_no_card(self) -> None:
        Ticket.objects.create(issue_url=PR_URL, role=Ticket.Role.REVIEWER)

        assert ask_owner_to_approve_post(PR_URL) is None
        assert ask_owner_to_approve_post("example/other!3") is None
        assert not DeferredQuestion.objects.exists()

    def test_the_card_names_the_merge_request_by_its_tickets_title(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", short_description="Keep the price steady")
        PullRequest.objects.create(ticket=ticket, url=PR_URL, repo="example/repo", iid="12")

        post = ask_owner_to_approve_post(PR_URL)

        assert post is not None
        assert post.evidence["about"] == {"kind": "merge_request", "title": "Keep the price steady", "url": PR_URL}


GITLAB_MR = "https://gitlab.com/acme-shop/platform/order-backend/-/merge_requests/38"
HEAD = "06e9b75294f0c1d3a8e7b6c5d4e3f2a1b0c9d8e7"
TITLE = "Keep `cart_total` rounding stable for ticket 19 in the order export"


class TestARealMergeRequestCard(TestCase):
    def _ask(self, *, ticket_overlay: str, reviewed_in: str = "") -> DeferredQuestion | None:
        if reviewed_in:
            Ticket.objects.create(overlay=reviewed_in, issue_url=GITLAB_MR, role=Ticket.Role.REVIEWER)
        ticket = Ticket.objects.create(
            overlay=ticket_overlay,
            issue_url="https://gitlab.com/acme-shop/platform/order-backend/-/issues/19",
            extra={"issue_title": TITLE},
        )
        PullRequest.objects.create(ticket=ticket, url=GITLAB_MR, repo="acme-shop/platform/order-backend", iid="38")
        host = MagicMock()
        host.fetch_live_head_sha.return_value = HEAD
        with patch("teatree.backends.loader.get_code_host_for_url", return_value=host):
            return ask_owner_to_approve_post(GITLAB_MR)

    def _assert_postable(self, row: DeferredQuestion | None) -> None:
        assert row is not None
        assert row.evidence["about"] == {
            "kind": "merge_request",
            "title": "Keep `cart total` rounding stable for ticket 19 in the order export",
            "url": GITLAB_MR,
            "head": HEAD,
        }
        assert card_rule_problems(row) == []
        assert text_problems(render_text(row)) == []

    def test_the_card_for_a_gitlab_merge_request_records_and_passes_the_post_rules(self) -> None:
        self._assert_postable(self._ask(ticket_overlay="t3-teatree"))

    def test_a_post_asked_from_another_overlay_still_names_the_merge_request_by_its_tickets_title(self) -> None:
        self._assert_postable(self._ask(ticket_overlay="t3-acme"))

    def test_a_review_of_the_merge_request_in_the_asking_overlay_does_not_make_it_a_colleagues(self) -> None:
        row = self._ask(ticket_overlay="t3-acme", reviewed_in="t3-teatree")

        self._assert_postable(row)
        assert row is not None
        assert row.evidence["private_context"] == {"overlay": "t3-acme"}
