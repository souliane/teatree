"""Sample GitLab merge request deliveries and the case every merge request reaction test starts from."""

import itertools
from typing import Any
from unittest.mock import patch

from django.test import TestCase, override_settings

from teatree.core.models import IncomingEvent, Mode, ModeOverride, PullRequest, Ticket
from teatree.core.views._gitlab_poll_payload import merge_request_payload
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord, ingest, reset_wake_floor
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from tests._incoming_event_handlers import TASKS_SETTING, loop_row

PROJECT = "team/project"
IID = 7
MR_URL = f"https://gitlab.com/{PROJECT}/-/merge_requests/{IID}"
ISSUE_URL = f"https://gitlab.com/{PROJECT}/-/issues/1"
LOOPS = ("ship", "inbox", "review", "followup", "housekeeping")
_DELIVERIES = itertools.count(1)


def merge_request_webhook(action: str, *, iid: int = IID) -> dict[str, Any]:
    return {
        "object_kind": "merge_request",
        "user": {"username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "object_attributes": {
            "iid": iid,
            "action": action,
            "state": {"merge": "merged", "close": "closed"}.get(action, "opened"),
            "updated_at": "2026-11-25 10:00:00 UTC",
            "url": f"https://gitlab.com/{PROJECT}/-/merge_requests/{iid}",
            "last_commit": {"id": "a" * 40},
        },
    }


def pipeline_webhook(status: str, *, pipeline_id: int = 900) -> dict[str, Any]:
    return {
        "object_kind": "pipeline",
        "user": {"username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "object_attributes": {"id": pipeline_id, "sha": "a" * 40, "status": status, "ref": "feature"},
        "merge_request": {"iid": IID, "title": "Show the delivery date"},
    }


def delivered(payload: dict[str, Any]) -> IngestionRecord:
    return gitlab_ingestion_record(
        payload,
        delivery_id=f"d-{next(_DELIVERIES)}",
        event_header="Merge Request Hook",
        origin=IncomingEvent.Origin.RELAY,
        occurred_at=None,
    )


def polled(action: str, *, actor: str = "") -> IngestionRecord:
    project = {"id": 101, "path_with_namespace": PROJECT}
    merge_request = {"iid": IID, "web_url": MR_URL, "sha": "a" * 40, "updated_at": "2026-11-25T10:00:00.000Z"}
    return gitlab_ingestion_record(
        merge_request_payload(project, merge_request, action=action, actor=actor),
        delivery_id="",
        event_header="",
        origin=IncomingEvent.Origin.POLL,
        occurred_at=None,
    )


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING, FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
class AdmittedLoopsCase(TestCase):
    """Every loop admitted, so a stored event is handled by its reactions when a test hands it over."""

    def setUp(self) -> None:
        reset_wake_floor()
        for loop in LOOPS:
            loop_row(loop)
        Mode.objects.update_or_create(name="stub-preset", defaults={"entries": dict.fromkeys(LOOPS, True)})
        ModeOverride.objects.set_override("stub-preset", reason="the loops a merge request event runs")
        self.enterContext(patch("teatree.loop.incoming_event_handling.broadcast_scanners", return_value=[]))

    @staticmethod
    def handle_stored() -> list[HandlingOutcome]:
        return [handle_incoming_event(row) for row in IncomingEvent.objects.filter(processed_at__isnull=True)]


class MergeRequestEventCase(AdmittedLoopsCase):
    """One author ticket in PR_OPENED with an open row for the merge request."""

    initial_row_state = PullRequest.State.OPEN

    def setUp(self) -> None:
        super().setUp()
        self.ticket = Ticket.objects.create(
            overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED, issue_url=ISSUE_URL
        )
        self.row = PullRequest.objects.create(
            ticket=self.ticket, url=MR_URL, repo=PROJECT, iid=str(IID), overlay="test", state=PullRequest.State.OPEN
        )
        PullRequest.objects.filter(pk=self.row.pk).update(state=self.initial_row_state)

    def deliver(self, record: IngestionRecord) -> list[HandlingOutcome]:
        ingest(record)
        return self.handle_stored()

    def states(self) -> tuple[str, str]:
        self.row.refresh_from_db()
        self.ticket.refresh_from_db()
        return self.row.state, self.ticket.state
