"""Every settled GitLab event row says how it ended, so the counts per outcome can be read from the table."""

from unittest.mock import patch

from teatree.core.models import IncomingEvent
from teatree.loop.incoming_event_handling import handle_incoming_event
from tests._overlay_hooks import stub_overlay
from tests.teatree_loop.test_incoming_event_handling_gitlab_families import GitLabFamilyTestCase, _event


def _outcome(event: IncomingEvent) -> str:
    event.refresh_from_db()
    return event.outcome


class TestTheOutcomeOfAnEvent(GitLabFamilyTestCase):
    def test_a_handled_event_is_handled(self) -> None:
        self.own_pr()
        event = _event("note", "create", "n-1", id=50)

        handle_incoming_event(event)

        assert _outcome(event) == IncomingEvent.Outcome.HANDLED

    def test_an_older_event_of_the_same_subject_is_superseded(self) -> None:
        self.own_pr()
        older = _event("pipeline", "failed", "p-1", id=900, status="failed")
        _event("pipeline", "success", "p-2", id=901, status="success")

        handle_incoming_event(older)

        assert _outcome(older) == IncomingEvent.Outcome.SUPERSEDED

    def test_a_wake_reads_the_delivered_payload_when_the_poll_row_it_loaded_has_been_replaced(self) -> None:
        self.own_pr()
        polled = _event("pipeline", "failed", "poll", id=900, status="failed")
        polled.origin = IncomingEvent.Origin.POLL
        polled.save(update_fields=["origin"])
        _event("pipeline", "success", "other", id=901, status="success")
        delivered = {**polled.payload_json, "object_attributes": {"id": 902, "status": "failed"}}
        assert (
            IncomingEvent.objects.take_over(
                polled.idempotency_key,
                [IncomingEvent.Origin.POLL],
                {"origin": IncomingEvent.Origin.WEBHOOK, "payload_json": delivered},
            )
            == polled.pk
        )

        handle_incoming_event(polled)

        assert _outcome(polled) == IncomingEvent.Outcome.HANDLED

    def test_an_event_the_overlay_does_not_admit_is_not_admitted(self) -> None:
        self.own_pr()
        overlay = stub_overlay(admits_incoming_event=lambda event: False)
        event = _event("note", "create", "n-3", id=52)

        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"o": overlay}):
            handle_incoming_event(event)

        assert _outcome(event) == IncomingEvent.Outcome.NOT_ADMITTED

    def test_an_event_still_waiting_has_no_outcome(self) -> None:
        assert _event("note", "create", "n-9", id=59).outcome == ""
