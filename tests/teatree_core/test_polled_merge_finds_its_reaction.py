"""Under the factory's own settings a polled merge is handed to the reaction that settles its ticket."""

from teatree.core.models import IncomingEvent
from teatree.core.views import _webhook_persistence
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.loop.scanners.event_reactions import lifecycle
from teatree.loop.scanners.event_reactions.router import reactions_for
from teatree.loop.scanners.gitlab_replay import merge_request_payload

PROJECT = {"id": 7, "path_with_namespace": "acme/app"}
MERGED_BY_SOMEONE_ELSE = {
    "iid": 1078,
    "state": "merged",
    "web_url": "https://gitlab.com/acme/app/-/merge_requests/1078",
    "sha": "a" * 40,
    "created_at": "2026-11-26T19:55:54Z",
    "updated_at": "2026-11-26T21:16:11Z",
}


def test_a_merge_the_replay_reads_is_stored_to_be_handled_not_settled_unread() -> None:
    record = gitlab_ingestion_record(
        merge_request_payload(PROJECT, MERGED_BY_SOMEONE_ELSE, action="merge"),
        delivery_id="",
        event_header="",
        origin=IncomingEvent.Origin.POLL,
        occurred_at=None,
    )

    assert lifecycle.MERGE_REQUEST_SETTLED in reactions_for(record.source, record.event_name, record.action)
    assert _webhook_persistence._handling_dispatch(record) is not None
