import tempfile
from datetime import timedelta
from pathlib import Path

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.operational_health import collect_signals
from teatree.core.factory.pending_pr_health import held_review_thread_signals
from teatree.core.models import PendingPullRequest, PullRequest, Ticket
from teatree.core.models.known_issue import KnownIssue, merge_refusal_fingerprint
from teatree.core.models.pending_pull_request import MAX_DRAIN_ATTEMPTS
from teatree.core.review.pr_inventory import PrInventoryEntry, write_inventory
from tests.factories import PullRequestFactory, TicketFactory


class PendingPrHealthTests(TestCase):
    def test_one_overdue_obligation_has_one_health_signal(self) -> None:
        row = PendingPullRequest.objects.owe(repo_path=str(Path.cwd()), branch="feat/owed", reason="pending")
        PendingPullRequest.objects.filter(pk=row.pk).update(drain_attempts=MAX_DRAIN_ATTEMPTS)

        signals = [signal for signal in collect_signals().signals if signal.kind == "pending_pr_overdue"]

        assert len(signals) == 1
        assert signals[0].fingerprint == f"pending-pr:{row.pk}"


_URL = "https://gitlab.example.com/group/product/-/merge_requests/12"


def _entry(*, threads: str = "3 unresolved", updated_ago: timedelta = timedelta(hours=6)) -> PrInventoryEntry:
    return PrInventoryEntry(
        url=_URL,
        repo="group/product",
        iid=12,
        title="feat: the change",
        created_at=(timezone.now() - timedelta(days=1)).isoformat(),
        updated_at=(timezone.now() - updated_ago).isoformat(),
        next_task="Resolve 3 unresolved thread(s)",
        decision="",
        ci="green",
        approvals="awaiting approval",
        threads=threads,
        draft=False,
    )


class TestReviewThreadsHeldBehindAnUnstartedTicket(TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _signals(self, entry: PrInventoryEntry, ticket: Ticket) -> list[str]:
        PullRequest.objects.all().delete()
        PullRequestFactory(ticket=ticket, url=_URL, repo="group/product", iid="12")
        write_inventory("t3-teatree", [entry], directory=self.directory)
        return [signal.summary for signal in held_review_thread_signals(directory=self.directory).signals]

    def test_open_threads_idle_for_hours_on_an_unstarted_ticket_name_the_hold(self) -> None:
        [summary] = self._signals(_entry(), TicketFactory(state=Ticket.State.NOT_STARTED))

        assert "3 unresolved" in summary
        assert _URL in summary
        assert "has not been started" in summary

    def test_a_merge_refusal_on_a_started_ticket_names_the_hold_too(self) -> None:
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED)
        KnownIssue.objects.create(
            fingerprint=merge_refusal_fingerprint(ticket.pk), kind="board_merge_refused", summary="refused"
        )

        [summary] = self._signals(_entry(), ticket)

        assert "merge refusal" in summary

    def test_threads_that_are_recent_resolved_or_on_a_started_ticket_raise_nothing(self) -> None:
        started = TicketFactory(state=Ticket.State.WORK_STARTED)

        assert self._signals(_entry(updated_ago=timedelta(minutes=10)), TicketFactory()) == []
        assert self._signals(_entry(threads="0 unresolved"), TicketFactory()) == []
        assert self._signals(_entry(), started) == []
