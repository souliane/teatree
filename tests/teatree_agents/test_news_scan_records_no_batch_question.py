"""A news scan and a triage batch record their candidates and mint no batch question nothing reads."""

from unittest import mock

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.models import (
    DeferredQuestion,
    PendingArticleSuggestion,
    PendingTriageRecommendation,
    Session,
    Task,
    Ticket,
)
from teatree.core.news_sources import NEWS_SOURCES
from teatree.verification.url_check import UrlCheckResult, UrlCheckStatus

URL = "https://example.com/eval"
NEWS = {
    "summary": "scanned today's editions",
    "source_reads": [{"url": NEWS_SOURCES[0].url, "read": True}],
    "article_suggestions": [{"title": "An agent eval harness", "url": URL, "rationale": "fits the eval lane"}],
}
ISSUE = "https://git.acme.example/widgets/issues/1"
TRIAGE = {
    "summary": "assessed one issue",
    "triage_recommendations": [{"issue_url": ISSUE, "verdict": "close", "rationale": "duplicate"}],
}


def _asked() -> list[tuple[str, str]]:
    return list(DeferredQuestion.objects.values_list("dedupe_marker", "audience"))


def _task(phase: str) -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, overlay="t3-teatree")
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase)


class TestAReactiveScanAsksTheOwnerNoBatchQuestion(TestCase):
    def setUp(self) -> None:
        reachable = mock.patch(
            "teatree.core.models.pending_article_suggestion.check_url",
            side_effect=lambda url: UrlCheckResult(url=url, status=UrlCheckStatus.OK, http_status=200),
        )
        self.enterContext(reachable)
        self.notify = self.enterContext(mock.patch("teatree.agents.reactive_envelope_recorders.notify_user"))

    def _scan(self, envelope: dict[str, object], phase: str = "scanning_news") -> Task:
        task = _task(phase)
        with self.captureOnCommitCallbacks(execute=True):
            record_result_envelope(task, envelope, phase=phase)
        return task

    def test_a_new_candidate_is_settled_and_delivered_but_asks_the_owner_nothing(self) -> None:
        task = self._scan(NEWS)

        assert _asked() == []
        assert list(PendingArticleSuggestion.objects.values_list("url", "status")) == [
            (URL, PendingArticleSuggestion.Status.DROPPED)
        ]
        assert [call.kwargs["idempotency_key"] for call in self.notify.call_args_list] == [f"news-digest:{task.pk}"]

    def test_a_rescan_of_a_recorded_candidate_adds_no_row_and_says_nothing_new(self) -> None:
        self._scan(NEWS)
        self.notify.reset_mock()

        self._scan(NEWS)

        assert _asked() == []
        assert PendingArticleSuggestion.objects.count() == 1
        assert "nothing new in the 1 source(s) read" in self.notify.call_args.args[0]

    def test_a_triage_batch_is_recorded_for_checking_and_asks_the_owner_nothing(self) -> None:
        self._scan(TRIAGE, phase="triage_assessing")

        assert _asked() == []
        assert list(PendingTriageRecommendation.objects.values_list("issue_url", "status")) == [
            (ISSUE, PendingTriageRecommendation.Status.PENDING)
        ]
