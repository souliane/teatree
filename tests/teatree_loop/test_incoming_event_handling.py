"""``handle_incoming_event``: claim, preset gate, dispatch, persist, then settle or retry."""

from datetime import timedelta
from unittest.mock import patch

import django.test
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.models import IncomingEvent, PullRequest, Task, Ticket
from teatree.core.models.incoming_event import MAX_INGEST_ATTEMPTS
from teatree.core.views._webhook_persistence import IngestionRecord, reset_wake_floor
from teatree.loop import incoming_event_handling
from teatree.loop.incoming_event_handling import NOTE_ADDED, SHIP_LOOP, handle_incoming_event
from teatree.loop.scanners import event_handlers
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loop.scanners.incoming_events import IncomingEventsScanner
from teatree.loops.apps import DeferredIngestDispatch
from teatree.loops.timer_chains import enqueue_loop_timer, pending_loop_timers
from tests._db_failure import LOCK_TIMEOUT_MESSAGE, database_failure
from tests._incoming_event_handlers import (
    ISSUE_URL,
    STUB_ACTION,
    TASKS_SETTING,
    loop_row,
    pending_review_event,
    preset_admitting,
    raises,
    registered,
    registry_of,
    starts_ticket,
)


@django.test.override_settings(USE_TZ=True)
class HandlingTestCase(django.test.TestCase):
    def setUp(self) -> None:
        loop_row()
        preset_admitting(admitted=True)
        self.event = pending_review_event()

    def reload(self) -> IncomingEvent:
        self.event.refresh_from_db()
        return self.event


class TestHandledEvent(HandlingTestCase):
    def test_success_creates_the_task_and_settles_the_row_identity_only(self) -> None:
        with registered():
            assert handle_incoming_event(self.event) is HandlingOutcome.PROCESSED

        row = self.reload()
        assert row.processed_at is not None
        assert (row.body, row.payload_json) == ("", {})
        assert Ticket.objects.get().issue_url == ISSUE_URL
        assert Task.objects.count() == 1

    def test_an_event_with_no_handler_is_left_untouched(self) -> None:
        self.event = pending_review_event(key="gitlab:d-2", event_name="deployment")

        assert handle_incoming_event(self.event) is HandlingOutcome.SKIPPED

        row = self.reload()
        assert (row.processed_at, row.attempts, row.next_retry_at) == (None, 0, None)


class TestFailures(HandlingTestCase):
    def assert_retry_scheduled(self) -> None:
        row = self.reload()
        assert row.processed_at is None
        assert row.attempts == 1
        assert row.next_retry_at is not None
        assert row.next_retry_at > timezone.now() - timedelta(seconds=1)
        assert row.payload_json == {"object_attributes": {"action": STUB_ACTION}}

    def test_a_handler_that_raises_leaves_the_row_pending_for_a_retry(self) -> None:
        with registered(raises):
            assert handle_incoming_event(self.event) is HandlingOutcome.RETRY

        self.assert_retry_scheduled()
        assert "stub failure" in self.reload().last_error

    def test_a_persistence_failure_leaves_the_row_pending_for_a_retry(self) -> None:
        with (
            registered(),
            patch.object(incoming_event_handling, "persist_agent_actions", side_effect=RuntimeError("db down")),
        ):
            assert handle_incoming_event(self.event) is HandlingOutcome.RETRY

        self.assert_retry_scheduled()
        assert "db down" in self.reload().last_error

    def test_a_zone_handler_that_fails_leaves_the_row_pending_for_a_retry_not_lost(self) -> None:
        with (
            registered(),
            patch.object(Ticket, "begin_planning", side_effect=database_failure()),
        ):
            assert handle_incoming_event(self.event) is HandlingOutcome.RETRY

        self.assert_retry_scheduled()
        assert "persist:t3:orchestrator" in self.reload().last_error
        assert LOCK_TIMEOUT_MESSAGE in self.reload().last_error
        assert not Task.objects.exists()

    def test_a_dispatch_error_entry_leaves_the_row_pending_for_a_retry(self) -> None:
        def fail_in_dispatch(signals: list, *, errors: dict[str, str]) -> list:
            errors["dispatch:issue_intake.admitted"] = "RuntimeError: no route"
            return []

        with registered(), patch.object(incoming_event_handling, "dispatch", fail_in_dispatch):
            assert handle_incoming_event(self.event) is HandlingOutcome.RETRY

        self.assert_retry_scheduled()
        assert "no route" in self.reload().last_error
        assert not Task.objects.exists()

    def test_the_last_allowed_failure_dead_letters_the_row(self) -> None:
        IncomingEvent.objects.filter(pk=self.event.pk).update(attempts=MAX_INGEST_ATTEMPTS - 1)

        with registered(raises):
            assert handle_incoming_event(IncomingEvent.objects.get()) is HandlingOutcome.DEAD_LETTERED

        assert self.reload().dead_lettered_at is not None


class TestPresetGate(HandlingTestCase):
    def test_a_loop_the_preset_switches_off_leaves_the_row_pending_until_it_is_admitted(self) -> None:
        preset_admitting(admitted=False)
        with registered():
            assert handle_incoming_event(self.event) is HandlingOutcome.DEFERRED

            row = self.reload()
            assert (row.processed_at, row.attempts, row.next_retry_at) == (None, 0, None)
            assert not Task.objects.exists()

            preset_admitting(admitted=True)
            IncomingEventsScanner(runner=handle_incoming_event).scan()

        assert self.reload().processed_at is not None
        assert Task.objects.count() == 1

    def test_a_handler_naming_a_loop_with_no_row_is_deferred_not_run(self) -> None:
        with registered(loop="no-such-loop"):
            assert handle_incoming_event(self.event) is HandlingOutcome.DEFERRED

        assert not Task.objects.exists()


class TestOneRunnerPerRow(HandlingTestCase):
    def _expire_claim(self, event: IncomingEvent) -> IncomingEvent:
        IncomingEvent.objects.filter(pk=event.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
        return IncomingEvent.objects.get(pk=event.pk)

    def test_an_expired_handler_cannot_schedule_a_retry_after_its_successor_finished(self) -> None:
        def finish_then_fail(event: IncomingEvent) -> list[ScanSignal]:
            successor = self._expire_claim(event)
            with registered(lambda _: []):
                assert handle_incoming_event(successor) is HandlingOutcome.PROCESSED
            return raises(event)

        with registered(finish_then_fail):
            outcome = handle_incoming_event(self.event)
        row = self.reload()
        assert row.processed_at is not None
        assert (row.attempts, row.last_error, outcome) == (0, "", HandlingOutcome.SKIPPED)

    def test_an_expired_handler_cannot_clear_its_successors_retry(self) -> None:
        def retry_then_finish(event: IncomingEvent) -> list[ScanSignal]:
            successor = self._expire_claim(event)
            with registered(raises):
                assert handle_incoming_event(successor) is HandlingOutcome.RETRY
            return []

        with registered(retry_then_finish):
            outcome = handle_incoming_event(self.event)
        row = self.reload()
        assert row.processed_at is None
        assert row.attempts == 1
        assert row.next_retry_at is not None
        assert outcome is HandlingOutcome.SKIPPED

    def test_an_expired_handler_cannot_dispatch_its_signals_after_another_runner_finishes(self) -> None:
        def finish_then_emit(event: IncomingEvent) -> list[ScanSignal]:
            successor = self._expire_claim(event)
            with registered(lambda _: []):
                assert handle_incoming_event(successor) is HandlingOutcome.PROCESSED
            return starts_ticket(event)

        with registered(finish_then_emit):
            assert handle_incoming_event(self.event) is HandlingOutcome.SKIPPED
        assert not Task.objects.exists()

    def test_a_row_another_runner_holds_is_left_alone(self) -> None:
        assert IncomingEvent.objects.claim_for_handling(self.event.pk, timezone.now()) is True

        with registered():
            assert handle_incoming_event(self.event) is HandlingOutcome.SKIPPED

        assert not Task.objects.exists()

    def test_a_wake_and_a_scanner_tick_holding_the_same_row_make_one_task(self) -> None:
        woken, ticked = IncomingEvent.objects.get(), IncomingEvent.objects.get()

        with registered():
            outcomes = [handle_incoming_event(woken), handle_incoming_event(ticked)]

        assert outcomes == [HandlingOutcome.PROCESSED, HandlingOutcome.SKIPPED]
        assert Task.objects.count() == 1


SLUG = "acme/widgets"
PR_ID = "7"


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING)
class ReviewEventTestCase(TestCase):
    def setUp(self) -> None:
        reset_wake_floor()
        loop_row(SHIP_LOOP)
        preset_admitting(SHIP_LOOP, admitted=True)
        self.far = timezone.now() + timedelta(hours=1)
        enqueue_loop_timer(SHIP_LOOP, run_after=self.far)

    def own_pr(
        self, *, state: str = PullRequest.State.OPEN, iid: str = PR_ID, role: str = Ticket.Role.AUTHOR
    ) -> PullRequest:
        ticket = Ticket.objects.create(issue_url=f"https://gitlab.com/{SLUG}/-/issues/1", role=role)
        return PullRequest.objects.create(
            ticket=ticket, url=f"https://gitlab.com/{SLUG}/-/merge_requests/{iid}", repo=SLUG, iid=iid, state=state
        )

    def handle(self, **fields: str) -> HandlingOutcome:
        event = pending_review_event(channel_ref=SLUG, thread_ref=PR_ID, event_name="note", action="", **fields)
        with registry_of(NOTE_ADDED):
            return handle_incoming_event(event)

    def next_tick(self) -> object:
        (row,) = pending_loop_timers(SHIP_LOOP)
        return row.run_after

    def assert_brought_forward(self) -> None:
        assert self.next_tick() <= timezone.now()

    def assert_left_alone(self) -> None:
        assert self.next_tick() == self.far


class TestOwnPullRequest(ReviewEventTestCase):
    def test_a_note_brings_the_ship_tick_forward(self) -> None:
        self.own_pr()

        assert self.handle() is HandlingOutcome.PROCESSED
        self.assert_brought_forward()

    def test_a_merge_request_awaiting_review_still_counts_as_ours(self) -> None:
        self.own_pr(state=PullRequest.State.REVIEW_REQUESTED)

        self.handle()

        self.assert_brought_forward()

    def test_a_github_check_suite_brings_the_tick_forward_for_its_pull_request_not_its_suite(self) -> None:
        self.own_pr()
        suite = {"id": 900020, "head_sha": "c" * 40, "pull_requests": [{"number": int(PR_ID)}]}
        event = pending_review_event(
            key="github:suite-1",
            source=IncomingEvent.Source.GITHUB,
            repo_key="github:101",
            event_name="check_suite",
            action="completed",
            channel_ref=SLUG,
            thread_ref="900020",
            payload_json={"repository": {"full_name": SLUG}, "check_suite": suite},
        )

        incoming_event_handling.follow_pipeline(event)

        self.assert_brought_forward()


class TestNotOurPullRequest(ReviewEventTestCase):
    def test_a_note_on_a_merge_request_with_no_row_wakes_nothing(self) -> None:
        self.own_pr(iid="99")

        assert self.handle() is HandlingOutcome.PROCESSED
        self.assert_left_alone()

    def test_a_note_on_a_merge_request_we_only_review_wakes_nothing(self) -> None:
        self.own_pr(role=Ticket.Role.REVIEWER)

        assert self.handle() is HandlingOutcome.PROCESSED
        self.assert_left_alone()

    def test_a_note_on_a_merged_merge_request_wakes_nothing(self) -> None:
        self.own_pr(state=PullRequest.State.MERGED)

        self.handle()

        self.assert_left_alone()

    def test_a_note_on_a_closed_merge_request_wakes_nothing(self) -> None:
        self.own_pr(state=PullRequest.State.CLOSED)

        self.handle()

        self.assert_left_alone()

    def test_an_event_without_a_merge_request_number_wakes_nothing(self) -> None:
        self.own_pr()
        event = pending_review_event(channel_ref=SLUG, thread_ref="", event_name="note", action="")

        with registry_of(NOTE_ADDED):
            assert handle_incoming_event(event) is HandlingOutcome.PROCESSED
        self.assert_left_alone()


class TestReviewPresetGate(ReviewEventTestCase):
    def test_a_preset_that_masks_the_ship_loop_defers_the_event(self) -> None:
        preset_admitting(SHIP_LOOP, admitted=False)
        self.own_pr()

        assert self.handle() is HandlingOutcome.DEFERRED
        self.assert_left_alone()


class TestRegistration(TestCase):
    def test_the_live_registry_holds_the_github_twins_and_the_app_lifecycle_handlers(self) -> None:
        assert event_handlers.HANDLERS.events("github") == {
            "check_suite",
            "installation",
            "installation_repositories",
            "pull_request",
            "pull_request_review",
        }

    def test_the_ingest_seam_stores_a_note_delivery_unsettled_through_the_live_registry(self) -> None:
        record = IngestionRecord(source="gitlab", idempotency_key="gitlab:n-1", event_name="note", action="")

        assert DeferredIngestDispatch().handles(record) is True
