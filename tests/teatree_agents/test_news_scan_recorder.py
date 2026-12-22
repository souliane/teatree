"""A news scan that read none of its sources fails, tells the owner once and is parked; one that read any completes."""

from unittest import mock

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.result_schema import check_evidence
from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.modelkit.dm_channel_policy import DmChannel, classify
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.question_card import MAX_EXHIBIT_CHARS
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind, classify_failure
from teatree.core.models import DeferredQuestion, PendingArticleSuggestion, Session, Task, TaskAttempt, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.news_sources import NEWS_SOURCES
from teatree.core.notify_types import NotifyOutcome
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.verification.url_check import UrlCheckResult, UrlCheckStatus
from tests._routed_dispatch_kit import admit_route_fallback_loop

PADDED_ROW = {
    "url": "https://addyosmani.com/blog/code-agent-orchestra/",
    "title": "The Code Agent Orchestra - what makes multi-agent coding work",
    "action": "drop",
    "base_red": False,
    "rationale": "Surfaced via WebSearch, not from a configured source.",
    "ticket_body": "",
    "duplicate_of": "",
    "ticket_title": "",
    "backlog_checked": False,
    "decision_reason": "Not deep-read because fetch was blocked.",
}
TASK_442_ENVELOPE = {
    "summary": "Scan failed to read any source: all 12 WebFetch calls were refused by the proxy.",
    "needs_user_input": False,
    "article_suggestions": [PADDED_ROW],
    "notes_for_next_phase": ["WebFetch is refused by the proxy for every host."],
}
CANDIDATE = {"title": "An agent eval harness", "url": "https://example.com/eval", "rationale": "fits the eval lane"}


def _every_source(*, read: bool) -> list[dict[str, object]]:
    return [{"url": source.url, "read": read} for source in NEWS_SOURCES]


def _unread_envelope() -> dict[str, object]:
    return {**TASK_442_ENVELOPE, "source_reads": _every_source(read=False)}


def _read_envelope(*suggestions: dict[str, object]) -> dict[str, object]:
    reads = _every_source(read=False)
    reads[0]["read"] = True
    return {"summary": "read one source", "source_reads": reads, "article_suggestions": list(suggestions)}


class _ANewsScan(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            mock.patch(
                "teatree.core.models.pending_article_suggestion.check_url",
                side_effect=lambda url: UrlCheckResult(url=url, status=UrlCheckStatus.OK, http_status=200),
            )
        )
        self.digest = self.enterContext(mock.patch("teatree.agents.reactive_envelope_recorders.notify_user"))
        self.alert = self.enterContext(
            mock.patch(
                "teatree.core.factory.access_failure.notify_user_outcome",
                return_value=NotifyOutcome(sent=True, channel="D1", ts="1.0"),
            )
        )

    def _scan(self, envelope: dict[str, object]) -> Task:
        ticket, _ = Ticket.objects.get_or_create(
            issue_url=LoopAnchorScheme.SCANNING_NEWS.url("t3-teatree"),
            defaults={"overlay": "t3-teatree", "role": Ticket.Role.AUTHOR},
        )
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="scanning-news"),
            phase="scanning_news",
        )
        task.claim(claimed_by="loop-slot")
        with self.captureOnCommitCallbacks(execute=True):
            record_result_envelope(task, envelope)
        return Task.objects.get(pk=task.pk)

    def _alert_keys(self) -> list[str]:
        return [call.kwargs["idempotency_key"] for call in self.alert.call_args_list]

    def _open_alerts(self) -> int:
        return KnownIssue.objects.open().filter(kind="access_refused").count()


class TestAScanThatReadNoSourceNeverRecordsSuccess(_ANewsScan):
    def test_the_envelope_of_task_442_fails_and_records_nothing(self) -> None:
        task = self._scan(TASK_442_ENVELOPE)

        assert task.status == Task.Status.FAILED
        assert PendingArticleSuggestion.objects.count() == 0
        self.digest.assert_not_called()

    def test_every_source_reported_unread_fails_as_a_missing_capability(self) -> None:
        task = self._scan(_unread_envelope())

        assert task.status == Task.Status.FAILED
        assert classify_failure(task.failure_reason) == FailureKind.CAPABILITY_MISSING
        assert PendingArticleSuggestion.objects.count() == 0
        self.digest.assert_not_called()

    def test_it_tells_the_owner_once_through_the_pushed_access_alert(self) -> None:
        self._scan(_unread_envelope())

        assert len(self._alert_keys()) == 1
        assert classify(audience=NotifyAudience.ADMIN_ESCALATION, idempotency_key=self._alert_keys()[0]) is (
            DmChannel.PUSH
        )
        assert self._open_alerts() == 1

    def test_a_read_page_outside_the_source_table_counts_as_no_source(self) -> None:
        reads = [*_every_source(read=False), {"url": PADDED_ROW["url"], "read": True}]

        task = self._scan({**TASK_442_ENVELOPE, "source_reads": reads})

        assert task.status == Task.Status.FAILED
        assert len(self._alert_keys()) == 1

    def test_a_second_unread_scan_keeps_one_open_alert(self) -> None:
        self._scan(_unread_envelope())
        self._scan(_unread_envelope())

        assert self._open_alerts() == 1

    def test_the_requeue_sweep_parks_it_without_a_card_or_a_rerun(self) -> None:
        admit_route_fallback_loop()
        task = self._scan(_unread_envelope())

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert DeferredQuestion.objects.count() == 0
        assert len(self._alert_keys()) == 1
        assert TaskAttempt.objects.filter(task=task).count() == 1


class TestAScanThatReadASourceCompletes(_ANewsScan):
    def test_it_records_the_candidate_and_pushes_the_digest(self) -> None:
        task = self._scan(_read_envelope(CANDIDATE))

        assert task.status == Task.Status.COMPLETED
        assert list(PendingArticleSuggestion.objects.values_list("url", flat=True)) == [CANDIDATE["url"]]
        key = self.digest.call_args.kwargs["idempotency_key"]
        assert classify(audience=self.digest.call_args.kwargs["audience"], idempotency_key=key) is DmChannel.PUSH

    def test_a_dated_edition_page_of_a_listed_source_counts_as_read(self) -> None:
        reads = [*_every_source(read=False), {"url": "https://tldr.tech/ai/2026-12-14", "read": True}]

        task = self._scan({"summary": "read the dated edition", "source_reads": reads, "article_suggestions": []})

        assert task.status == Task.Status.COMPLETED
        assert self._alert_keys() == []

    def test_a_quiet_day_completes_with_no_padded_row_and_one_line_saying_nothing_new(self) -> None:
        task = self._scan(_read_envelope())

        assert task.status == Task.Status.COMPLETED
        assert PendingArticleSuggestion.objects.count() == 0
        assert "nothing new in the 1 source(s) read" in self.digest.call_args.args[0]

    def test_it_closes_the_alert_an_earlier_unread_scan_opened(self) -> None:
        self._scan(_unread_envelope())
        assert self._open_alerts() == 1

        self._scan(_read_envelope())

        assert self._open_alerts() == 0


class TestTheEvidenceGateNeverAsksForPadding:
    def test_a_report_of_every_source_unread_satisfies_the_gate(self) -> None:
        assert check_evidence({"summary": "x", "source_reads": _every_source(read=False)}, "scanning_news") == ""

    def test_a_scan_with_no_source_report_is_missing_evidence(self) -> None:
        assert check_evidence(TASK_442_ENVELOPE, "scanning_news")
        assert check_evidence({"summary": "x", "source_reads": []}, "scanning_news")


class TestALongProposalDoesNotStopTheBatch(_ANewsScan):
    def test_a_long_and_a_short_proposal_are_both_carded_and_the_digest_posts(self) -> None:
        def proposal(url: str, body: str) -> dict[str, object]:
            return {
                "url": url,
                "title": url,
                "action": "file",
                "base_red": False,
                "rationale": "fits",
                "ticket_title": f"Proposal from {url}",
                "ticket_body": body,
                "backlog_checked": True,
                "decision_reason": "",
                "duplicate_of": "",
            }

        self._scan(
            _read_envelope(
                proposal("https://example.com/long", "x" * (MAX_EXHIBIT_CHARS + 1)),
                proposal("https://example.com/short", "Add the date to report exports."),
            )
        )
        assert DeferredQuestion.owner_pending().count() == 2
        self.digest.assert_called_once()
