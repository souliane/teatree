"""A merged or closed merge request settles its pull request rows and its ticket by reaction, on the forge's live state.

The ingest entry point, the registry, the claim and the board reconcile's own ticket decisions run for real on stored
sample payloads; only the forge reads are faked.
"""

from datetime import timedelta
from io import StringIO
from typing import cast
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import CodeHostBackend, PrMergeState, PrOpenState
from teatree.core.factory.operational_health import collect_signals
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import IncomingEvent, PullRequest, Ticket
from teatree.core.models.ticket_review_admission import SKIP_REASON_KEY
from teatree.core.pr_message import PrMessage
from teatree.core.views import _webhook_persistence
from teatree.core.views._webhook_persistence import ingest, set_ingest_dispatch
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    IID,
    ISSUE_URL,
    MR_URL,
    PROJECT,
    MergeRequestEventCase,
    delivered,
    merge_request_webhook,
    polled,
)


class FakeForge:
    """The live forge: the merge request's state, and every state read made of it."""

    def __init__(self, state: PrOpenState) -> None:
        self.state = state
        self.reads: list[str] = []

    def open_state(self, url: str) -> PrOpenState:
        self.reads.append(url)
        return self.state

    def query(self, ref: PrRef) -> CodeHostQuery:
        return CodeHostQuery(ref=ref, backend=cast("CodeHostBackend", self))

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        _ = (slug, pr_id)
        return PrMergeState(state="MERGED", merge_commit_oid="a" * 40)

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage:
        _ = (slug, pr_id)
        return PrMessage(title="A change", body=f"Closes {ISSUE_URL}", url=MR_URL)

    def list_issue_related_prs(self, *, issue_url: str) -> list[RawAPIDict]:
        _ = issue_url
        return [{"url": MR_URL, "closes": True, "state": "merged"}]


class LifecycleTestCase(MergeRequestEventCase):
    forge_state = PrOpenState.MERGED

    def setUp(self) -> None:
        super().setUp()
        self.forge = FakeForge(self.forge_state)
        self.enterContext(patch("teatree.loop.scanners.event_reactions.lifecycle.pr_open_state", self.forge.open_state))
        self.enterContext(patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", side_effect=self.forge.query))


class TestAMergedMergeRequest(LifecycleTestCase):
    def test_its_delivery_merges_the_row_and_the_ticket_it_belongs_to(self) -> None:
        assert self.deliver(delivered(merge_request_webhook("merge"))) == [HandlingOutcome.PROCESSED]

        assert self.states() == (PullRequest.State.MERGED, Ticket.State.MERGED)

    def test_its_delivery_records_the_review_of_it_settled_so_the_head_poll_reads_it_no_more(self) -> None:
        review = Ticket.objects.create(issue_url=MR_URL, role=Ticket.Role.REVIEWER, extra={"reviewed_sha": "c" * 40})
        Ticket.objects.filter(pk=review.pk).update(state=Ticket.State.REVIEW_DELIVERED)

        self.deliver(delivered(merge_request_webhook("merge")))

        review.refresh_from_db()
        assert review.extra[SKIP_REASON_KEY] == "merged"

    def test_the_board_reconcile_after_it_finds_nothing_left_to_do_and_a_poll_of_the_change_adds_nothing(self) -> None:
        self.deliver(delivered(merge_request_webhook("merge")))
        self.deliver(delivered(merge_request_webhook("merge")))
        self.deliver(polled("merge"))

        assert self.states() == (PullRequest.State.MERGED, Ticket.State.MERGED)
        assert reconcile_board(probe_forge=False).applied == ()
        assert self.forge.reads == [MR_URL]

    def test_an_event_the_forge_now_contradicts_settles_nothing(self) -> None:
        self.forge.state = PrOpenState.OPEN

        assert self.deliver(delivered(merge_request_webhook("merge"))) == [HandlingOutcome.PROCESSED]

        assert self.states() == (PullRequest.State.OPEN, Ticket.State.PR_OPENED)

    def test_a_forge_that_does_not_answer_keeps_the_delivery_to_retry_and_settles_nothing(self) -> None:
        self.forge.state = PrOpenState.UNKNOWN

        outcomes = self.deliver(delivered(merge_request_webhook("merge")))

        assert outcomes == [HandlingOutcome.RETRY]
        assert self.states() == (PullRequest.State.OPEN, Ticket.State.PR_OPENED)
        (event,) = IncomingEvent.objects.all()
        assert (event.processed_at, event.attempts) == (None, 1)

    def test_an_event_that_names_no_merge_request_reads_no_forge(self) -> None:
        nameless = merge_request_webhook("merge")
        del nameless["object_attributes"]["iid"]

        self.deliver(delivered(nameless))

        assert self.forge.reads == []
        assert self.states() == (PullRequest.State.OPEN, Ticket.State.PR_OPENED)

    def test_a_merge_request_nothing_here_follows_reads_no_forge(self) -> None:
        self.deliver(delivered(merge_request_webhook("merge", iid=99)))

        assert self.forge.reads == []
        assert self.states() == (PullRequest.State.OPEN, Ticket.State.PR_OPENED)


class TestAMergeRequestThatIsATicketOfItsOwn(LifecycleTestCase):
    """A reviewer ticket's own URL is the merge request: the board's rules B and C settle it at the event too."""

    def setUp(self) -> None:
        super().setUp()
        self.reviewer_ticket = Ticket.objects.create(
            overlay="test", role=Ticket.Role.REVIEWER, state=Ticket.State.WORK_STARTED, issue_url=f"{MR_URL[:-1]}8"
        )

    def test_a_merged_one_closes_the_review_with_no_row_to_name_it(self) -> None:
        assert self.deliver(delivered(merge_request_webhook("merge", iid=8))) == [HandlingOutcome.PROCESSED]

        self.reviewer_ticket.refresh_from_db()
        assert self.reviewer_ticket.state == Ticket.State.REVIEW_DELIVERED
        assert self.forge.reads == [self.reviewer_ticket.issue_url]

    def test_a_closed_one_does_too_and_an_open_one_leaves_it_be(self) -> None:
        self.forge.state = PrOpenState.OPEN
        self.deliver(delivered(merge_request_webhook("close", iid=8)))
        self.reviewer_ticket.refresh_from_db()
        assert self.reviewer_ticket.state == Ticket.State.WORK_STARTED

        self.forge.state = PrOpenState.CLOSED
        later = merge_request_webhook("close", iid=8)
        later["object_attributes"]["updated_at"] = "2026-11-25 10:05:00 UTC"
        self.deliver(delivered(later))
        self.reviewer_ticket.refresh_from_db()
        assert self.reviewer_ticket.state == Ticket.State.REVIEW_DELIVERED


class TestAClosedMergeRequest(LifecycleTestCase):
    forge_state = PrOpenState.CLOSED

    def test_its_delivery_closes_the_row_and_leaves_the_ticket_to_carry_on(self) -> None:
        assert self.deliver(delivered(merge_request_webhook("close"))) == [HandlingOutcome.PROCESSED]

        assert self.states() == (PullRequest.State.CLOSED, Ticket.State.PR_OPENED)

    def test_a_reopened_one_is_not_a_settlement(self) -> None:
        self.forge.state = PrOpenState.OPEN

        self.deliver(delivered(merge_request_webhook("reopen")))

        assert self.forge.reads == []
        assert self.states() == (PullRequest.State.OPEN, Ticket.State.PR_OPENED)


def unsettled_gitlab_event(key: str, *, waiting: timedelta) -> IncomingEvent:
    return IncomingEvent.objects.create(
        source=IncomingEvent.Source.GITLAB,
        idempotency_key=key,
        event_name="merge_request",
        action="update",
        received_at=timezone.now() - waiting,
    )


def health_fingerprints() -> set[str]:
    return {signal.fingerprint for signal in collect_signals().signals}


def run_events(*args: str) -> tuple[str, str, int]:
    out, err = StringIO(), StringIO()
    try:
        call_command("events", *args, stdout=out, stderr=err)
    except SystemExit as exit_:
        return out.getvalue(), err.getvalue(), int(exit_.code or 0)
    return out.getvalue(), err.getvalue(), 0


class TestADeliveryWhoseHandlingKeptFailing(LifecycleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.rechecks = self.enterContext(patch("teatree.loop.incoming_event_handling.recheck_approval_checks"))
        self.forge.state = PrOpenState.UNKNOWN
        ingest(delivered(merge_request_webhook("merge")))
        self.event = IncomingEvent.objects.get()

    def fail_until_dead_lettered(self) -> list[HandlingOutcome]:
        outcomes = []
        for _ in range(5):
            outcomes.append(handle_incoming_event(IncomingEvent.objects.get(pk=self.event.pk)))
            IncomingEvent.objects.filter(pk=self.event.pk).update(next_retry_at=None)
        return outcomes

    def test_it_is_kept_listed_and_shown_on_the_health_chip_until_it_is_replayed(self) -> None:
        outcomes = self.fail_until_dead_lettered()

        assert outcomes == [HandlingOutcome.RETRY] * 4 + [HandlingOutcome.DEAD_LETTERED]
        assert "gitlab-events:dead-letters" in health_fingerprints()
        out, _, code = run_events("dead-letters")
        assert code == 0
        assert f"{self.event.pk}  gitlab/merge_request/merge  {PROJECT}!{IID}  5 attempts" in out
        assert "ForgeStateUnreadError" in out

        self.forge.state = PrOpenState.MERGED
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            out, _, code = run_events("replay", str(self.event.pk))
        assert (code, len(callbacks)) == (0, 1)
        assert "gitlab-events:dead-letters" not in health_fingerprints()
        assert handle_incoming_event(IncomingEvent.objects.get(pk=self.event.pk)) is HandlingOutcome.PROCESSED

        assert self.states() == (PullRequest.State.MERGED, Ticket.State.MERGED)
        self.rechecks.assert_called_once()

    def test_nothing_is_listed_before_a_delivery_failed(self) -> None:
        out, _, code = run_events("dead-letters")

        assert (code, out.strip()) == (0, "none")

    def test_a_replay_with_no_consumer_to_wake_still_hands_the_delivery_back_to_the_drain(self) -> None:
        self.fail_until_dead_lettered()
        previous = _webhook_persistence._INGEST.dispatch
        self.addCleanup(set_ingest_dispatch, previous)
        set_ingest_dispatch(None)

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            _, _, code = run_events("replay", str(self.event.pk))

        assert (code, callbacks) == (0, [])
        assert IncomingEvent.objects.get(pk=self.event.pk).dead_lettered_at is None

    def test_a_replay_of_a_handled_delivery_changes_nothing_and_says_so(self) -> None:
        self.fail_until_dead_lettered()
        self.forge.state = PrOpenState.MERGED
        run_events("replay", str(self.event.pk))
        handle_incoming_event(IncomingEvent.objects.get(pk=self.event.pk))

        _, err, code = run_events("replay", str(self.event.pk))

        assert (code, "handled already" in err) == (1, True)
        assert self.states() == (PullRequest.State.MERGED, Ticket.State.MERGED)
        self.rechecks.assert_called_once()

    def test_a_delivery_dead_lettered_on_receipt_is_refused_a_replay(self) -> None:
        malformed = IncomingEvent.objects.create(
            source=IncomingEvent.Source.GITLAB,
            idempotency_key="gitlab:malformed",
            dead_lettered_at=timezone.now(),
            last_error="not JSON",
        )

        _, err, code = run_events("replay", str(malformed.pk))

        assert (code, "no handler failed on it" in err) == (1, True)

    def test_an_id_that_names_no_delivery_is_refused(self) -> None:
        assert run_events("replay", "999999")[2] == 1


class TestADeliveryLeftWaiting(TestCase):
    def test_it_shows_on_the_health_chip_once_it_has_waited_a_quarter_of_an_hour(self) -> None:
        unsettled_gitlab_event("gitlab:fresh", waiting=timedelta(minutes=14))
        assert "gitlab-events:backlog" not in health_fingerprints()

        unsettled_gitlab_event("gitlab:stale", waiting=timedelta(minutes=20))

        (signal,) = (s for s in collect_signals().signals if s.fingerprint == "gitlab-events:backlog")
        assert "has waited 20m" in signal.summary

    def test_a_delivery_of_another_source_is_not_a_gitlab_backlog(self) -> None:
        stale = unsettled_gitlab_event("slack:stale", waiting=timedelta(minutes=20))
        IncomingEvent.objects.filter(pk=stale.pk).update(source=IncomingEvent.Source.SLACK)

        assert "gitlab-events:backlog" not in health_fingerprints()
