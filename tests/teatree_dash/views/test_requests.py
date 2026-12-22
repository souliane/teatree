"""The requests page shows every agent request from the one question store and what settled it."""

import re
from dataclasses import replace
from html import unescape

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.dash.views.base import NAV_ITEMS
from teatree.dash.views.requests import PAGE_SIZE
from tests._owner_channel import OWNER_CARD
from tests.teatree_dash.ac_markup import badge_words
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}
RULE_ASK = "May I push to the branch of the other ticket?"
PENDING_ASK = "Can this run's authorized worker access be restored so I can read the issue and continue?"


def _rule_row(question: str = RULE_ASK) -> DeferredQuestion:
    row = DeferredQuestion.record(question)
    row.apply_delegated("Do not push", actor="ladder", rule="Push only to the run's own ticket branch.", evidence={})
    return row


def _admin_card() -> DeferredQuestion:
    row = DeferredQuestion.record("Post the release note to the colleague?", card=OWNER_CARD)
    answered = row.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answered is not None
    DeferredQuestionAudit.objects.create(question=answered, action="answered", resolver_id="slack:U0ADMIN")
    return row


def _request(page: str, ask: str) -> str:
    [row] = [row for row in re.findall(r"<li [^>]*data-request=.*?</li>", page, re.DOTALL) if escape(ask) in row]
    return row


def _tally(page: str) -> dict[str, int]:
    figures = re.findall(r'<div class="stat-title">(.*?)</div><div class="stat-value">(\d+)', page)
    return {unescape(kind): int(issued) for kind, issued in figures}


class TestTheRequestsPage(TestCase):
    def _page(self) -> str:
        response = self.client.get(reverse("dash:requests"), **_LOOPBACK)
        assert response.status_code == 200
        return response.content.decode()

    def test_the_nav_offers_the_requests_page(self) -> None:
        assert ("dash:requests", "Requests") in NAV_ITEMS

    def test_each_request_shows_its_agent_its_ask_and_what_settled_it(self) -> None:
        _rule_row()
        DeferredQuestion.record(PENDING_ASK)

        page = self._page()

        by_rule, waiting = _request(page, RULE_ASK), _request(page, PENDING_ASK)
        assert "A rule of yours answered within a minute" in by_rule
        assert "Push only to the run&#x27;s own ticket branch." in by_rule
        assert (badge_words(by_rule), badge_words(waiting)) == (["Answered"], ["Waits"])
        assert "answered" not in waiting

    def test_the_weekly_count_of_admin_cards_is_by_class(self) -> None:
        _admin_card()
        DeferredQuestion.record(
            "Give the run a wider credential?", card=replace(OWNER_CARD, decision=AdminDecision.CREDENTIALS)
        )

        page = self._page()

        assert _tally(page) == {
            "Speaking in an admin's name": 1,
            "New spending": 0,
            "Irreversible deletion": 0,
            "Anything else": 1,
        }

    def test_the_page_reads_the_same_number_of_queries_however_many_requests_there_are(self) -> None:
        counts = []
        for size in (2, 6):
            for index in range(size):
                _rule_row(f"{RULE_ASK} {size}-{index}")
            with CaptureQueriesContext(connection) as captured:
                self._page()
            counts.append(len(captured.captured_queries))

        assert counts[0] == counts[1]

    def test_the_page_shows_the_newest_requests_up_to_its_size(self) -> None:
        DeferredQuestion.objects.bulk_create(
            DeferredQuestion(question=f"Request {index}?", audience=DeferredQuestion.Audience.INTERNAL)
            for index in range(PAGE_SIZE + 1)
        )
        oldest = DeferredQuestion.objects.order_by("created_at", "pk").first()
        assert oldest is not None

        shown = re.findall(r'data-request="\d+">.*?<p>(.*?)</p>', self._page(), re.DOTALL)

        assert len(shown) == PAGE_SIZE
        assert oldest.question not in shown
