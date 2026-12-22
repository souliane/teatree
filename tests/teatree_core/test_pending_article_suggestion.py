"""Durable news candidates preserve URL verification and scan dedupe."""

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.appliers import apply_answered
from teatree.core.answering.news_candidate_card import record_decision
from teatree.core.modelkit.question_card import MAX_EXHIBIT_CHARS
from teatree.core.models import PendingArticleSuggestion
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.verification.url_check import UrlCheckResult, UrlCheckStatus
from tests._card_options import check_offered_choices

_URL = "https://tldr.tech/ai/2026-05-27#some-agent-eval-harness"


def _resolves(url: str) -> UrlCheckResult:
    return UrlCheckResult(url, UrlCheckStatus.OK, http_status=200)


def _unresolved(url: str) -> UrlCheckResult:
    return UrlCheckResult(url, UrlCheckStatus.UNRESOLVED, http_status=404, detail="HTTP 404")


def _network_error(url: str) -> UrlCheckResult:
    return UrlCheckResult(url, UrlCheckStatus.NETWORK_ERROR, detail="timed out")


class PendingArticleSuggestionTests(TestCase):
    def test_record_candidate_creates_pending_row(self) -> None:
        """A candidate is initially PENDING until the recorder settles it."""
        row = PendingArticleSuggestion.record_candidate(
            url=_URL,
            title="An agent eval harness",
            summary="Pattern we lack",
            overlay="t3-teatree",
            url_checker=_resolves,
        )

        assert row is not None
        assert row.status == PendingArticleSuggestion.Status.PENDING
        assert row.url == _URL
        assert row.title == "An agent eval harness"
        assert row.overlay == "t3-teatree"
        # The scanner recorder, not this constructor, decides whether to file.
        assert row.issue_url == ""
        assert row.decided_at is None

    def test_record_candidate_is_idempotent_by_url(self) -> None:
        """Re-scanning the same article URL does not enqueue a duplicate."""
        first = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)
        assert first is not None

        second = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)

        # Dedup by URL hash — the second scan returns None (already queued).
        assert second is None
        assert PendingArticleSuggestion.objects.filter(url_hash=first.url_hash).count() == 1

    def test_rescan_of_queued_candidate_skips_the_url_probe(self) -> None:
        """Dedup-first: a re-scan of an already-queued article does not re-probe."""
        calls: list[str] = []

        def _counting_checker(url: str) -> UrlCheckResult:
            calls.append(url)
            return UrlCheckResult(url, UrlCheckStatus.OK, http_status=200)

        first = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_counting_checker)
        assert first is not None

        second = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_counting_checker)

        assert second is None
        # Probed once — for the genuinely-new candidate — not again on the re-scan.
        assert calls == [_URL]

    def test_record_candidate_dedup_survives_a_decided_row(self) -> None:
        """A previously approved/rejected URL is not re-enqueued on the next scan."""
        first = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)
        assert first is not None
        first.reject()

        again = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)

        assert again is None
        assert PendingArticleSuggestion.objects.count() == 1

    def test_blank_url_is_not_enqueued(self) -> None:
        """A blank URL never produces a candidate row."""
        assert PendingArticleSuggestion.record_candidate(url="   ") is None
        assert PendingArticleSuggestion.objects.count() == 0

    def test_unresolved_url_is_dropped(self) -> None:
        """A fabricated / 404 URL is dropped — no candidate row."""
        result = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_unresolved)

        assert result is None
        assert PendingArticleSuggestion.objects.count() == 0

    def test_resolving_url_is_recorded(self) -> None:
        """A URL that resolves is recorded — the anti-vacuity pair for the drop."""
        result = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)

        assert result is not None
        assert PendingArticleSuggestion.objects.count() == 1

    def test_network_error_records_anyway(self) -> None:
        """A transient network failure never drops a possibly-real article (fail-open)."""
        result = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_network_error)

        assert result is not None
        assert result.status == PendingArticleSuggestion.Status.PENDING

    def test_approve_marks_row_and_records_issue_url(self) -> None:
        """Legacy approval still stamps the issue URL."""
        row = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)
        assert row is not None
        before = timezone.now()

        row.approve(issue_url="https://github.com/souliane/teatree/issues/9999")

        row.refresh_from_db()
        assert row.status == PendingArticleSuggestion.Status.APPROVED
        assert row.issue_url == "https://github.com/souliane/teatree/issues/9999"
        assert row.decided_at is not None
        assert row.decided_at >= before

    def test_reject_marks_row_without_issue(self) -> None:
        """Rejection records the decision and never files an issue."""
        row = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)
        assert row is not None

        row.reject()

        row.refresh_from_db()
        assert row.status == PendingArticleSuggestion.Status.REJECTED
        assert row.issue_url == ""
        assert row.decided_at is not None

    def test_settle_filed_refuses_a_missing_issue_url(self) -> None:
        row = PendingArticleSuggestion.record_candidate(url=_URL, url_checker=_resolves)
        assert row is not None

        with pytest.raises(ValueError, match="needs an issue URL"):
            row.settle_filed(issue_url="", reason="created_new")

        row.refresh_from_db()
        assert row.status == PendingArticleSuggestion.Status.PENDING
        assert row.decided_at is None

    def test_hash_url_is_stable_and_whitespace_insensitive(self) -> None:
        """The dedup hash ignores surrounding whitespace on the URL."""
        assert PendingArticleSuggestion.hash_url(_URL) == PendingArticleSuggestion.hash_url(f"  {_URL}  ")

    def test_str_names_status_and_title(self) -> None:
        """The repr surfaces pk, status, and a title slice for admin/log readability."""
        row = PendingArticleSuggestion.record_candidate(url=_URL, title="An agent eval harness", url_checker=_resolves)
        assert row is not None
        rendered = str(row)
        assert "pending" in rendered
        assert "An agent eval harness" in rendered


class TestTheNewsChoice(TestCase):
    def test_each_emitted_news_choice_records_the_decision(self) -> None:
        article = PendingArticleSuggestion.record_candidate(
            url="https://example.com/report-exports", title="Report exports", url_checker=_resolves
        )
        assert article is not None
        record_decision(
            article,
            {
                "action": "file",
                "backlog_checked": True,
                "base_red": False,
                "ticket_title": "Export report dates",
                "ticket_body": "Add the date to report exports.",
            },
        )
        card = DeferredQuestion.owner_pending().get()

        def check(label: str) -> None:
            assert card.apply_answer(label, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
            assert apply_answered(question_ids=[card.pk]) == 1
            assert apply_answered(question_ids=[card.pk]) == 0
            article.refresh_from_db()
            if label == article.KEEP:
                assert article.status == article.Status.APPROVED
            elif label == article.DECLINE:
                assert article.status == article.Status.REJECTED
            else:
                pytest.fail(f"No news outcome for {label}")

        check_offered_choices(card, check)

    def test_a_proposal_too_long_for_a_card_keeps_its_card_and_its_full_text(self) -> None:
        article = PendingArticleSuggestion.record_candidate(
            url="https://example.com/long-proposal", title="Long proposal", url_checker=_resolves
        )
        assert article is not None
        body = "x" * (MAX_EXHIBIT_CHARS + 1)
        record_decision(
            article,
            {
                "action": "file",
                "backlog_checked": True,
                "base_red": False,
                "ticket_title": "A long proposal",
                "ticket_body": body,
            },
        )
        card = DeferredQuestion.owner_pending().get()
        assert card.evidence["private_context"]["ticket_body"] == body
        assert len(card.evidence.get("exhibit", "")) <= MAX_EXHIBIT_CHARS
        article.refresh_from_db()
        assert article.status == article.Status.PENDING
