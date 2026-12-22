"""A GitLab note, pipeline or merge-request event brings the ship tick forward for our own open merge request.

Only the clock, the Slack backends and the overlay are faked; the stored row, the registry, the claim and the wake run
for real. An older event of a subject that has a newer one pending is settled without waking anything.
"""

from datetime import timedelta
from typing import Any
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.models import IncomingEvent, PullRequest, Ticket
from teatree.core.views._webhook_persistence import reset_wake_floor
from teatree.loop.incoming_event_handling import SHIP_LOOP, handle_incoming_event
from teatree.loop.job_identity import Domain
from teatree.loop.scanners import event_handlers
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loops.timer_chains import enqueue_loop_timer, pending_loop_timers
from tests._incoming_event_handlers import TASKS_SETTING, loop_row, preset_admitting
from tests._overlay_hooks import stub_overlay

PROJECT = "team/project"
IID = 7


def _event(kind: str, action: str, key: str, *, iid: int = IID, **attributes: Any) -> IncomingEvent:
    payload: dict[str, Any] = {
        "object_kind": kind,
        "user": {"username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "object_attributes": {"action": action, **attributes},
    }
    if kind == "merge_request":
        payload["object_attributes"]["iid"] = iid
    else:
        payload["merge_request"] = {"iid": iid}
    return IncomingEvent.objects.create(
        source=IncomingEvent.Source.GITLAB,
        origin=IncomingEvent.Origin.RELAY,
        event_name=kind,
        action=action,
        repo_key="gitlab:101",
        actor="colleague",
        channel_ref=PROJECT,
        thread_ref=str(iid),
        payload_json=payload,
        idempotency_key=f"gitlab:{key}",
    )


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING)
class GitLabFamilyTestCase(TestCase):
    def setUp(self) -> None:
        reset_wake_floor()
        loop_row(SHIP_LOOP)
        preset_admitting(SHIP_LOOP, admitted=True)
        self.far = timezone.now() + timedelta(hours=1)
        enqueue_loop_timer(SHIP_LOOP, run_after=self.far)
        self.enterContext(patch("teatree.loop.incoming_event_handling.broadcast_scanners", return_value=[]))

    @staticmethod
    def admit_review_loop() -> None:
        loop_row(Domain.REVIEW.value)
        preset_admitting(SHIP_LOOP, admitted=True, also=(Domain.REVIEW.value,))

    def own_pr(self, *, role: str = Ticket.Role.AUTHOR) -> None:
        ticket = Ticket.objects.create(issue_url=f"https://gitlab.example.com/{PROJECT}/-/issues/1", role=role)
        PullRequest.objects.create(
            ticket=ticket,
            url=f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{IID}",
            repo=PROJECT,
            iid=str(IID),
            state=PullRequest.State.OPEN,
        )

    def assert_brought_forward(self) -> None:
        (row,) = pending_loop_timers(SHIP_LOOP)
        assert row.run_after <= timezone.now()

    def assert_left_alone(self) -> None:
        (row,) = pending_loop_timers(SHIP_LOOP)
        assert row.run_after == self.far


class TestTheFamiliesThatWakeTheShipTick(GitLabFamilyTestCase):
    def test_a_note_on_our_open_merge_request_wakes_it(self) -> None:
        self.own_pr()

        outcome = handle_incoming_event(_event("note", "create", "n-1", id=50))

        assert outcome is HandlingOutcome.PROCESSED
        self.assert_brought_forward()

    def test_a_finished_pipeline_of_our_merge_request_wakes_it(self) -> None:
        self.own_pr()

        outcome = handle_incoming_event(_event("pipeline", "failed", "p-1", id=900, status="failed"))

        assert outcome is HandlingOutcome.PROCESSED
        self.assert_brought_forward()

    def test_a_merge_request_update_wakes_it(self) -> None:
        self.own_pr()
        self.admit_review_loop()

        assert handle_incoming_event(_event("merge_request", "update", "m-1")) is HandlingOutcome.PROCESSED
        self.assert_brought_forward()

    def test_an_event_of_a_merge_request_we_only_review_wakes_nothing(self) -> None:
        self.own_pr(role=Ticket.Role.REVIEWER)

        handle_incoming_event(_event("note", "create", "n-2", id=51))

        self.assert_left_alone()

    def test_a_pipeline_that_names_no_merge_request_wakes_nothing(self) -> None:
        self.own_pr()
        event = _event("pipeline", "success", "p-2", id=901, status="success")
        event.thread_ref = ""
        event.save(update_fields=["thread_ref"])

        handle_incoming_event(event)

        self.assert_left_alone()

    def test_a_note_the_overlay_does_not_admit_is_settled_and_wakes_nothing(self) -> None:
        self.own_pr()
        overlay = stub_overlay(admits_incoming_event=lambda event: False)
        event = _event("note", "create", "n-3", id=52)

        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"o": overlay}):
            assert handle_incoming_event(event) is HandlingOutcome.SKIPPED

        event.refresh_from_db()
        assert event.processed_at is not None
        self.assert_left_alone()

    def test_a_pipeline_still_running_is_noted_and_wakes_nothing(self) -> None:
        self.own_pr()

        outcome = handle_incoming_event(_event("pipeline", "running", "p-3", id=902, status="running"))

        assert outcome is HandlingOutcome.PROCESSED
        self.assert_left_alone()
        assert event_handlers.HANDLERS.lookup("gitlab", "pipeline", "success") is not None
        assert event_handlers.HANDLERS.lookup("gitlab", "note", "create") is not None


class TestAnOlderEventOfTheSameSubject(GitLabFamilyTestCase):
    def test_a_pipeline_older_than_a_pending_one_is_settled_and_wakes_nothing(self) -> None:
        self.own_pr()
        older = _event("pipeline", "failed", "p-old", id=100, status="failed")
        _event("pipeline", "success", "p-new", id=200, status="success")

        assert handle_incoming_event(older) is HandlingOutcome.SKIPPED

        older.refresh_from_db()
        assert older.processed_at is not None
        self.assert_left_alone()

    def test_the_newest_pipeline_is_handled(self) -> None:
        self.own_pr()
        _event("pipeline", "failed", "p-old", id=100, status="failed")
        newest = _event("pipeline", "success", "p-new", id=200, status="success")

        assert handle_incoming_event(newest) is HandlingOutcome.PROCESSED
        self.assert_brought_forward()

    def test_equal_versions_are_both_handled(self) -> None:
        self.own_pr()
        first = _event("pipeline", "success", "p-a", id=300, status="success")
        _event("pipeline", "failed", "p-b", id=300, status="failed")

        assert handle_incoming_event(first) is HandlingOutcome.PROCESSED

    def test_an_event_with_no_version_is_handled_not_discarded(self) -> None:
        self.own_pr()
        no_version = _event("note", "create", "n-a")
        _event("note", "create", "n-b", id=500)

        assert handle_incoming_event(no_version) is HandlingOutcome.PROCESSED

    def test_a_merge_request_update_older_than_a_pending_one_is_settled(self) -> None:
        self.own_pr()
        self.admit_review_loop()
        older = _event("merge_request", "update", "m-old", updated_at="2026-11-17 08:00:00 UTC")
        _event("merge_request", "approved", "m-new", updated_at="2026-11-17 08:05:00 UTC")

        assert handle_incoming_event(older) is HandlingOutcome.SKIPPED

    def test_a_newer_event_of_another_merge_request_supersedes_nothing(self) -> None:
        self.own_pr()
        mine = _event("pipeline", "failed", "p-mine", id=100, status="failed")
        _event("pipeline", "success", "p-other", iid=99, id=900, status="success")

        assert handle_incoming_event(mine) is HandlingOutcome.PROCESSED
