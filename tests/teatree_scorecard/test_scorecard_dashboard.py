"""The dashboard shows the stored scorecard lines and never computes a card."""

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from teatree.core.models import PullRequest, Ticket
from teatree.dash.cycle_time import StoredScorecard, _merged_tickets
from teatree.dash.ticket_detail import build_ticket_detail
from teatree.scorecard.classes import CauseClass
from teatree.scorecard.constants import MR_KEY, TICKET_KEY
from teatree.scorecard.mr_card import MrCard
from tests._scorecard_kit import at, move, task, ticket
from tests.teatree_dash.ac_markup import badges

_URL = "https://gitlab.com/example-group/example-product/-/merge_requests/98"
_MR_LINE = "Scorecard MR example-product!98: push to merge 10.0 h."
_TICKET_LINE = "Scorecard ticket #654: factory 9.4 h scored."


def _stored() -> Ticket:
    row = ticket(654, state=Ticket.State.MERGED)
    move(row, "not_started", "work_started", at(0))
    move(row, "work_started", "pr_opened", at(20))
    move(row, "pr_opened", "merged", at(30))
    task(row, "coding", created=at(0), admitted=at(1))
    PullRequest.objects.create(ticket=row, url=_URL, state=PullRequest.State.MERGED)
    row.merge_extra(
        set_keys={TICKET_KEY: {"line": _TICKET_LINE}},
        merge_into_dicts={MR_KEY: {_URL: {"line": _MR_LINE}}},
    )
    return row


@pytest.mark.django_db
class TestTheDashboardReadsTheStoredLines(TestCase):
    def test_the_cycle_time_rows_carry_the_stored_merge_request_line_by_ticket_and_url(self) -> None:
        row = _stored()

        assert _merged_tickets([row.pk]).scorecards == {(row.pk, _URL): StoredScorecard(line=_MR_LINE)}

    def test_a_merged_pull_request_without_a_stored_card_has_no_line(self) -> None:
        row = ticket(655, state=Ticket.State.MERGED)

        assert _merged_tickets([row.pk]).scorecards == {}

    def test_the_ticket_drawer_carries_the_stored_ticket_line(self) -> None:
        row = _stored()

        assert build_ticket_detail(row.pk).scorecard == _TICKET_LINE

    def test_the_ticket_drawer_of_a_ticket_with_no_card_has_an_empty_scorecard(self) -> None:
        row = ticket(656)

        assert build_ticket_detail(row.pk).scorecard == ""


@pytest.mark.django_db
class TestTheCyclePageShowsTheLine(TestCase):
    def test_each_merged_pull_request_card_carries_its_stored_scorecard_line(self) -> None:
        _stored()
        user = get_user_model().objects.create_user("dash-reader", is_staff=True, is_superuser=True)
        self.client.force_login(user)

        response = self.client.get(reverse("dash:cycle_time"))

        assert response.status_code == 200
        page = response.content.decode()

        assert f"<p>{_MR_LINE}</p>" in page

    def test_a_card_stored_with_its_badges_is_drawn_as_badges_and_not_as_its_sentence(self) -> None:
        row = _stored()
        card = MrCard(
            url=_URL,
            title="Show the delivery date in the cart",
            ticket_id=row.pk,
            pushed_at=at(20),
            merged_at=at(22.5),
            hours={cause.value: 0.0 for cause in CauseClass} | {"factory": 1.7, "unclassified": 0.9},
            review_wait=None,
            version_times=(at(20),),
            ci_red_heads=2,
            rework_rounds=0,
            head_moves_after_review=0,
            cleared_to_merged_hours=None,
            keystone_human_touches=0,
            chain_by_hand=("rubric",),
        )
        row.merge_extra(merge_into_dicts={MR_KEY: {_URL: card.to_dict()}})
        user = get_user_model().objects.create_user("dash-badge-reader", is_staff=True, is_superuser=True)
        self.client.force_login(user)

        page = self.client.get(reverse("dash:cycle_time")).content.decode()

        assert card.one_line() not in page
        drawn = {(word, value, tone) for word, value, tone, _title in badges(page)}
        assert {("push to merge", "2.5 h", "neutral"), ("CI-red heads", "2", "warn")} <= drawn
        assert ("chain artifacts by hand", "1", "danger") in drawn
