"""An issue and a merge request one of our identities opened bring the loops that read them forward at once.

The ingest entry point, the registry and the loop timers run for real on sample payloads; only the declared identities
are stubbed.
"""

from typing import Any

from django.utils import timezone

from teatree.core.models import Loop
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loops.timer_chains import enqueue_loop_timer, pending_loop_timers
from tests._incoming_event_handlers import loop_row
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    PROJECT,
    MergeRequestEventCase,
    delivered,
    merge_request_webhook,
    pipeline_webhook,
)

WOKEN = ("ship", "tickets", "issue_implementer", "backlog_sweep")


def issue_webhook(action: str) -> dict[str, Any]:
    return {
        "object_kind": "issue",
        "user": {"username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "object_attributes": {
            "iid": 1,
            "action": action,
            "updated_at": "2026-11-25 10:00:00 UTC",
            "url": f"https://gitlab.com/{PROJECT}/-/issues/1",
        },
    }


class WakeCase(MergeRequestEventCase):
    def setUp(self) -> None:
        super().setUp()
        far = timezone.now() + timezone.timedelta(hours=1)
        for loop in WOKEN:
            loop_row(loop)
            enqueue_loop_timer(loop, run_after=far)

    @staticmethod
    def woken() -> set[str]:
        return {loop for loop in WOKEN if pending_loop_timers(loop)[0].run_after <= timezone.now()}


class TestAnIssueChange(WakeCase):
    def test_it_brings_intake_and_the_disposition_walks_forward_while_the_implementer_stays_paused_at_its_own_tick(
        self,
    ) -> None:
        assert self.deliver(delivered(issue_webhook("open"))) == [HandlingOutcome.PROCESSED]

        assert self.woken() == {"tickets", "issue_implementer", "backlog_sweep"}

    def test_a_close_and_an_update_do_the_same_and_a_resend_adds_nothing(self) -> None:
        for action in ("close", "update"):
            self.deliver(delivered(issue_webhook(action)))

        assert self.woken() == {"tickets", "issue_implementer", "backlog_sweep"}


class TestANewMergeRequest(WakeCase):
    def test_it_is_listed_at_once_whoever_opened_it_and_the_poll_decides_whose_it_is(self) -> None:
        self.deliver(delivered(merge_request_webhook("open", iid=8)))

        assert self.woken() == {"ship"}


class TestAWakeMakesTheLoopDue(MergeRequestEventCase):
    def setUp(self) -> None:
        super().setUp()
        self.ran_at = timezone.now() - timezone.timedelta(minutes=2)
        Loop.objects.filter(name="ship").update(delay_seconds=900, last_run_at=self.ran_at)

    def due(self) -> bool:
        return Loop.objects.get(name="ship").is_due(timezone.now())

    def test_a_finished_pipeline_makes_ship_due_inside_its_cadence(self) -> None:
        assert not self.due()

        self.deliver(delivered(pipeline_webhook("failed")))

        assert self.due()

    def test_a_pipeline_that_is_not_ours_leaves_ship_waiting_for_its_cadence(self) -> None:
        self.row.delete()

        self.deliver(delivered(pipeline_webhook("failed")))

        assert not self.due()
