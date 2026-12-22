"""The pipeline poll of an own merge request stands down while its pipeline events arrive.

The forge read is counted, not made; the delivery stamp, the handler and the reader's memo run for real.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.models import PullRequest, Ticket
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.scanners.my_prs_ci import BoundedCiEnricher, reset_ci_memo
from tests._incoming_event_handlers import TASKS_SETTING, loop_row, preset_admitting
from tests.teatree_loop.test_incoming_event_handling_gitlab_families import IID, PROJECT, _event

URL = f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{IID}"
SHA = "a" * 40
TICKS = 4


@dataclass
class CountedForge:
    verdict: str = "pending"
    reads: list[str] = field(default_factory=list)

    def __call__(self, url: str) -> str:
        self.reads.append(url)
        return self.verdict


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING)
class TestThePipelinePollStandsDown(TestCase):
    def setUp(self) -> None:
        reset_ci_memo()
        self.addCleanup(reset_ci_memo)
        self.forge = CountedForge()
        self.own_merge_request(IID)

    @staticmethod
    def own_merge_request(iid: int) -> None:
        ticket = Ticket.objects.create(
            issue_url=f"https://gitlab.example.com/{PROJECT}/-/issues/{iid}", role=Ticket.Role.AUTHOR
        )
        url = f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{iid}"
        PullRequest.objects.create(ticket=ticket, url=url, repo=PROJECT, iid=str(iid), state=PullRequest.State.OPEN)

    def tick(self) -> str:
        return BoundedCiEnricher(resolve=self.forge).status_for(url=URL, head_sha=SHA)

    def reads_over_ticks(self) -> int:
        assert [self.tick() for _ in range(TICKS)] == ["pending"] * TICKS
        return len(self.forge.reads)

    def test_without_a_delivery_every_tick_reads_the_forge(self) -> None:
        assert self.reads_over_ticks() == TICKS

    def test_while_deliveries_arrive_a_pending_pipeline_is_read_once_and_again_on_its_event(self) -> None:
        PullRequest.objects.record_pipeline_delivery(slug=PROJECT, pr_id=IID)

        assert self.reads_over_ticks() == 1

        self.forge.verdict = "green"
        PullRequest.objects.record_pipeline_delivery(slug=PROJECT, pr_id=IID)
        assert self.tick() == "success"
        assert len(self.forge.reads) == 2

    def test_a_stale_delivery_lets_the_poll_run_again(self) -> None:
        PullRequest.objects.record_pipeline_delivery(slug=PROJECT, pr_id=IID, at=timezone.now() - timedelta(hours=1))

        assert self.reads_over_ticks() == TICKS

    def test_a_delivery_of_another_merge_request_is_no_evidence(self) -> None:
        self.own_merge_request(IID + 1)
        PullRequest.objects.record_pipeline_delivery(slug=PROJECT, pr_id=IID + 1)

        assert self.reads_over_ticks() == TICKS

    def test_a_running_pipeline_event_is_the_evidence_and_wakes_nothing(self) -> None:
        loop_row("ship")
        preset_admitting("ship", admitted=True)
        with patch("teatree.loop.scanners.event_reactions.loops.wake_loop") as wake:
            handle_incoming_event(_event("pipeline", "running", "p-running", id=900, status="running"))

        wake.assert_not_called()
        assert self.reads_over_ticks() == 1
