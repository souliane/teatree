"""One GitLab change of each family, delivered by the relay, brings the same loops forward and writes the same rows.

The ingest entry point, the registry, the claim and the wake run for real; only the Slack broadcasts are faked.
"""

import itertools
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import IncomingEvent, Mode, ModeOverride, PullRequest, Ticket
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord, IngestOutcome, ingest, reset_wake_floor
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.job_identity import Domain
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loops.timer_chains import enqueue_loop_timer, pending_loop_timers
from tests._incoming_event_handlers import TASKS_SETTING, loop_row

PROJECT = "team/project"
IID = 7
HEAD = "a" * 40
SHIP, INBOX, REVIEW, FOLLOWUP = (Domain.SHIP.value, Domain.INBOX.value, Domain.REVIEW.value, Domain.FOLLOWUP.value)
LOOPS = (SHIP, INBOX, REVIEW, FOLLOWUP)
_DELIVERIES = itertools.count(1)


def _envelope(kind: str, attributes: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "object_kind": kind,
        "user": {"username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "object_attributes": attributes,
        **extra,
    }


def merge_request_webhook(action: str = "update", *, updated_at: str = "2026-11-23 10:00:00 UTC") -> dict[str, Any]:
    attributes = {
        "iid": IID,
        "action": action,
        "state": "opened",
        "updated_at": updated_at,
        "last_commit": {"id": HEAD},
    }
    return _envelope("merge_request", attributes)


def pipeline_webhook(status: str = "success", *, pipeline_id: int = 900) -> dict[str, Any]:
    attributes = {"id": pipeline_id, "sha": HEAD, "status": status, "ref": "feature"}
    return _envelope("pipeline", attributes, merge_request={"iid": IID})


def note_webhook(note_id: int = 50) -> dict[str, Any]:
    attributes = {"id": note_id, "note": "please fix", "action": "create", "updated_at": "2026-11-23 10:00:00 UTC"}
    return _envelope("note", attributes, merge_request={"iid": IID, "last_commit": {"id": HEAD}})


def relayed(payload: dict[str, Any]) -> IngestionRecord:
    return gitlab_ingestion_record(
        payload,
        delivery_id=f"d-{next(_DELIVERIES)}",
        event_header="",
        origin=IncomingEvent.Origin.RELAY,
        occurred_at=None,
    )


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING)
class ReplayTestCase(TestCase):
    def setUp(self) -> None:
        reset_wake_floor()
        self.far = timezone.now() + timedelta(hours=1)
        for loop in LOOPS:
            loop_row(loop)
            enqueue_loop_timer(loop, run_after=self.far)
        Mode.objects.update_or_create(name="stub-preset", defaults={"entries": dict.fromkeys(LOOPS, True)})
        ModeOverride.objects.set_override("stub-preset", reason="the loops a replayed change brings forward")
        self.enterContext(patch("teatree.loop.incoming_event_handling.broadcast_scanners", return_value=[]))
        unread_forge = SimpleNamespace(live_head_sha=str, required_checks_status=lambda: "unreadable")
        self.enterContext(patch.object(CodeHostQuery, "for_ref", return_value=unread_forge))
        ticket = Ticket.objects.create(issue_url=f"https://gitlab.example.com/{PROJECT}/-/issues/1")
        PullRequest.objects.create(
            ticket=ticket,
            url=f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{IID}",
            repo=PROJECT,
            iid=str(IID),
            state=PullRequest.State.OPEN,
        )

    def brought_forward(self) -> set[str]:
        return {loop for loop in LOOPS if pending_loop_timers(loop)[0].run_after <= timezone.now()}

    @staticmethod
    def pipeline_noted() -> bool:
        return PullRequest.objects.pipeline_poll_stands_down(slug=PROJECT, pr_id=IID, last_read=timezone.now())

    def stored_and_handled(self, record: IngestionRecord) -> IncomingEvent:
        with override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=False):
            ingest(record)
        (row,) = IncomingEvent.objects.filter(processed_at__isnull=True)
        assert handle_incoming_event(row) is HandlingOutcome.PROCESSED
        return row


class TestARelayedChange(ReplayTestCase):
    def test_a_merge_request_update_brings_ship_inbox_and_followup_forward(self) -> None:
        row = self.stored_and_handled(relayed(merge_request_webhook()))

        assert (row.event_name, row.action, row.channel_ref, row.thread_ref) == (
            "merge_request",
            "update",
            PROJECT,
            "7",
        )
        assert self.brought_forward() == {SHIP, INBOX, FOLLOWUP}
        assert not self.pipeline_noted()

    def test_a_finished_pipeline_stores_nothing_brings_ship_and_followup_forward_and_is_noted(self) -> None:
        with override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=False):
            assert ingest(relayed(pipeline_webhook())) is IngestOutcome.SIGNALLED

        assert not IncomingEvent.objects.exists()
        assert self.brought_forward() == {SHIP, FOLLOWUP}
        assert self.pipeline_noted()

    def test_a_note_brings_only_ship_forward(self) -> None:
        row = self.stored_and_handled(relayed(note_webhook()))

        assert (row.event_name, row.action, row.thread_ref) == ("note", "create", "7")
        assert self.brought_forward() == {SHIP}

    def test_a_merge_request_opened_brings_its_loops_forward_at_once(self) -> None:
        ingest(relayed(merge_request_webhook("open")))

        assert self.brought_forward() == {SHIP, INBOX, FOLLOWUP}

    def test_handled_at_once_it_brings_the_same_loops_forward_and_leaves_one_settled_identity_row(self) -> None:
        ingest(relayed(note_webhook()))

        (row,) = IncomingEvent.objects.all()
        assert (row.processed_at is not None, row.outcome, row.payload_json) == (
            True,
            IncomingEvent.Outcome.HANDLED,
            {},
        )
        assert self.brought_forward() == {SHIP}


def polled(payload: dict[str, Any]) -> IngestionRecord:
    return gitlab_ingestion_record(
        payload, delivery_id="", event_header="", origin=IncomingEvent.Origin.POLL, occurred_at=timezone.now()
    )


class TestAPolledChange(ReplayTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.wakes = self.enterContext(patch("teatree.loops.incoming_event_wake.wake_incoming_event"))

    def polled_and_handled(self, payload: dict[str, Any]) -> IncomingEvent:
        with self.captureOnCommitCallbacks(execute=True):
            ingest(polled(payload))
        (row,) = IncomingEvent.objects.filter(processed_at__isnull=True)
        self.wakes.enqueue.assert_called_once_with(event_pk=row.pk)
        assert self.brought_forward() == set()
        assert handle_incoming_event(row) is HandlingOutcome.PROCESSED
        return row

    def test_is_stored_and_woken_never_handled_inside_the_poll_and_then_brings_the_same_loops_forward(self) -> None:
        row = self.polled_and_handled(merge_request_webhook())

        assert (row.origin, row.event_name, row.action, row.thread_ref) == ("poll", "merge_request", "update", "7")
        assert self.brought_forward() == {SHIP, INBOX, FOLLOWUP}

    def test_a_note_brings_only_ship_forward(self) -> None:
        self.polled_and_handled(note_webhook())

        assert self.brought_forward() == {SHIP}

    def test_a_finished_pipeline_stores_nothing_brings_ship_and_followup_forward_but_is_no_delivery_evidence(
        self,
    ) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            assert ingest(polled(pipeline_webhook())) is IngestOutcome.SIGNALLED

        self.wakes.enqueue.assert_not_called()
        assert not IncomingEvent.objects.exists()
        assert self.brought_forward() == {SHIP, FOLLOWUP}
        assert not self.pipeline_noted()

    def test_polled_again_unchanged_it_is_a_duplicate(self) -> None:
        ingest(polled(note_webhook()))

        assert ingest(polled(note_webhook())) is IngestOutcome.DUPLICATE
        assert IncomingEvent.objects.count() == 1

    def test_its_webhook_arriving_later_takes_over_the_one_polled_row(self) -> None:
        ingest(polled(note_webhook()))

        assert ingest(relayed(note_webhook())) is IngestOutcome.NEW
        assert list(IncomingEvent.objects.values_list("origin", flat=True)) == [IncomingEvent.Origin.RELAY]

    def test_a_poll_arriving_after_its_webhook_is_a_duplicate(self) -> None:
        ingest(relayed(note_webhook()))

        assert ingest(polled(note_webhook())) is IngestOutcome.DUPLICATE
        assert list(IncomingEvent.objects.values_list("origin", flat=True)) == [IncomingEvent.Origin.RELAY]

    def test_a_change_already_handled_from_its_webhook_is_a_duplicate_that_runs_no_reaction(self) -> None:
        ingest(relayed(note_webhook()))
        self.wakes.enqueue.reset_mock()

        assert ingest(polled(note_webhook())) is IngestOutcome.DUPLICATE
        assert IncomingEvent.objects.count() == 1
        self.wakes.enqueue.assert_not_called()

    def test_a_change_no_reaction_reads_is_kept_as_a_settled_identity_and_wakes_nothing(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            ingest(polled(merge_request_webhook("unlabeled")))

        (row,) = IncomingEvent.objects.all()
        assert (row.processed_at is not None, row.payload_json) == (True, {})
        self.wakes.enqueue.assert_not_called()
        ingest(relayed(merge_request_webhook("unlabeled")))
        assert IncomingEvent.objects.count() == 1

    def test_a_merge_request_opened_brings_its_loops_forward_at_once(self) -> None:
        self.polled_and_handled(merge_request_webhook("open"))

        assert self.brought_forward() == {SHIP, INBOX, FOLLOWUP}
