"""A CI status of a merge request we authored is never stored: it brings the ship loop forward, whose scan decides.

The ingest entry point, the wake, the scan, the claim, the dispatch and the task persistence run for real on stored
sample payloads; only the forge's listing is faked.
"""

import itertools
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.pr_url_record import forge_pr_url, record_pr_url
from teatree.core.models import IncomingEvent, Loop, Mode, ModeOverride, PullRequest, RedMrFixAttempt, Task, Ticket
from teatree.core.views._gitlab_poll_payload import pipeline_payload
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord, IngestOutcome, ingest, reset_wake_floor
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.my_prs import MyPrsScanner
from tests._incoming_event_handlers import TASKS_SETTING, loop_row
from tests.teatree_loop.test_scanners import FakeCodeHost

PROJECT = "team/project"
IID = 7
HEAD = "a" * 40
NEWER_HEAD = "b" * 40
MR_URL = f"https://gitlab.com/{PROJECT}/-/merge_requests/{IID}"
LOOPS = ("ship", "inbox", "review", "followup")
_DELIVERIES = itertools.count(1)


@dataclass
class FakeForge:
    head: str = HEAD
    verdict: str = "failed"
    reads: list[str] = field(default_factory=list)

    def live_head_sha(self) -> str:
        self.reads.append("head")
        return self.head

    def required_checks_status(self) -> str:
        self.reads.append("checks")
        return self.verdict


def pipeline_webhook(status: str = "failed", *, sha: str = HEAD, pipeline_id: int = 900) -> dict[str, Any]:
    return {
        "object_kind": "pipeline",
        "user": {"username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "object_attributes": {"id": pipeline_id, "sha": sha, "status": status, "ref": "feature"},
        "merge_request": {"iid": IID, "title": "Show the delivery date"},
    }


def delivered(payload: dict[str, Any]) -> IngestionRecord:
    return gitlab_ingestion_record(
        payload,
        delivery_id=f"d-{next(_DELIVERIES)}",
        event_header="Pipeline Hook",
        origin=IncomingEvent.Origin.RELAY,
        occurred_at=None,
    )


def polled(status: str = "failed") -> IngestionRecord:
    project = {"id": 101, "path_with_namespace": PROJECT}
    pipeline = {"id": 900, "sha": HEAD, "status": status, "ref": "feature", "user": {"username": "colleague"}}
    return gitlab_ingestion_record(
        pipeline_payload(project, pipeline, merge_request={"iid": IID}),
        delivery_id="",
        event_header="",
        origin=IncomingEvent.Origin.POLL,
        occurred_at=None,
    )


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING, FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
class OwnPipelineTestCase(TestCase):
    def setUp(self) -> None:
        reset_wake_floor()
        for loop in LOOPS:
            loop_row(loop)
        Mode.objects.update_or_create(name="stub-preset", defaults={"entries": dict.fromkeys(LOOPS, True)})
        ModeOverride.objects.set_override("stub-preset", reason="the loops a pipeline of an own merge request runs")
        self.forge = FakeForge()
        self.enterContext(patch.object(CodeHostQuery, "for_ref", return_value=self.forge))
        self.enterContext(patch("teatree.loop.fix_dispatch._live_head", side_effect=lambda _url: self.forge.head))
        self.enterContext(patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None))
        self.enterContext(patch("teatree.loop.incoming_event_handling.broadcast_scanners", return_value=[]))
        ticket = Ticket.objects.create(issue_url=f"https://gitlab.com/{PROJECT}/-/issues/1")
        PullRequest.objects.create(ticket=ticket, url=MR_URL, repo=PROJECT, iid=str(IID), state=PullRequest.State.OPEN)

    @staticmethod
    def ship_scan(status: str = "failed") -> None:
        listed = {"iid": IID, "title": "t", "web_url": MR_URL, "sha": HEAD, "head_pipeline": {"status": status}}
        persist_agent_actions(dispatch(MyPrsScanner(host=FakeCodeHost(user="alice", my_prs=[listed])).scan()))

    @staticmethod
    def woken() -> set[str]:
        return set(Loop.objects.filter(woken_at__isnull=False).values_list("name", flat=True))

    @staticmethod
    def fix_tasks() -> list[Task]:
        return list(Task.objects.filter(execution_reason__contains=MR_URL))

    @staticmethod
    def fix_claims() -> int:
        return RedMrFixAttempt.objects.filter(pr_url=MR_URL, head_sha=HEAD, kind=RedMrFixAttempt.Kind.CI_RED).count()


class TestARedPipelineOfAnOwnMergeRequest(OwnPipelineTestCase):
    def test_its_delivery_stores_nothing_reads_no_forge_and_brings_the_ship_and_merge_loops_forward(self) -> None:
        assert ingest(delivered(pipeline_webhook())) is IngestOutcome.SIGNALLED

        assert (IncomingEvent.objects.count(), self.forge.reads, self.fix_tasks()) == (0, [], [])
        assert self.woken() == {"ship", "followup"}

    def test_the_scan_it_brings_forward_starts_one_fix(self) -> None:
        ingest(delivered(pipeline_webhook()))
        self.ship_scan()

        (task,) = self.fix_tasks()
        assert task.ticket.role == Ticket.Role.AUTHOR
        assert self.fix_claims() == 1

    def test_a_resend_a_poll_and_two_scans_of_the_same_head_still_start_one_fix(self) -> None:
        ingest(delivered(pipeline_webhook()))
        ingest(delivered(pipeline_webhook()))
        ingest(polled())
        self.ship_scan()
        self.ship_scan()

        assert (len(self.fix_tasks()), self.fix_claims(), IncomingEvent.objects.count()) == (1, 1, 0)

    def test_a_red_event_the_forge_now_calls_green_starts_nothing(self) -> None:
        ingest(delivered(pipeline_webhook()))
        self.ship_scan(status="success")

        assert self.fix_tasks() == []


class TestAPipelineThatBringsNothingForward(OwnPipelineTestCase):
    def test_a_pipeline_of_a_merge_request_we_did_not_author_wakes_no_loop(self) -> None:
        PullRequest.objects.all().delete()

        ingest(delivered(pipeline_webhook()))

        assert (self.woken(), IncomingEvent.objects.count()) == (set(), 0)

    def test_a_running_pipeline_is_delivery_evidence_and_wakes_no_loop(self) -> None:
        ingest(delivered(pipeline_webhook("running")))

        assert self.woken() == set()
        assert PullRequest.objects.pipeline_poll_stands_down(slug=PROJECT, pr_id=IID, last_read=timezone.now())

    def test_a_polled_red_pipeline_wakes_the_ship_loop_and_is_no_delivery_evidence(self) -> None:
        ingest(polled())

        assert "ship" in self.woken()
        assert not PullRequest.objects.pipeline_poll_stands_down(slug=PROJECT, pr_id=IID, last_read=timezone.now())

    def test_a_loop_the_preset_switches_off_is_not_woken(self) -> None:
        Mode.objects.filter(name="stub-preset").update(entries=dict.fromkeys(LOOPS, False))

        assert ingest(delivered(pipeline_webhook())) is IngestOutcome.SIGNALLED

        assert self.woken() == set()

    def test_a_pipeline_the_overlay_does_not_admit_wakes_no_loop_and_is_no_delivery_evidence(self) -> None:
        with patch("teatree.loop.incoming_event_handling.overlay_admits", return_value=False):
            assert ingest(delivered(pipeline_webhook())) is IngestOutcome.SIGNALLED

        assert self.woken() == set()
        assert not PullRequest.objects.pipeline_poll_stands_down(slug=PROJECT, pr_id=IID, last_read=timezone.now())

    def test_a_reaction_that_raises_is_left_to_the_poll_and_stores_nothing(self) -> None:
        with patch("teatree.loop.incoming_event_handling.wake", side_effect=OSError("database away")):
            assert ingest(delivered(pipeline_webhook())) is IngestOutcome.SIGNALLED

        assert (self.woken(), IncomingEvent.objects.count()) == (set(), 0)


#: The merge request as the GitLab create call answers it, and as the open-merge-request list shows it.
CREATE_RESPONSE = {"id": 31, "iid": IID, "project_id": 101, "web_url": MR_URL, "sha": HEAD, "source_branch": "feature"}
LIST_ENTRY = {**CREATE_RESPONSE, "title": "Show the delivery date", "head_pipeline": {"status": "failed"}}


class TestTheFixClaimKey(OwnPipelineTestCase):
    def setUp(self) -> None:
        super().setUp()
        PullRequest.objects.all().delete()
        ticket = Ticket.objects.get()
        record_pr_url(ticket, forge_pr_url(CREATE_RESPONSE), "feature")

    def test_the_ship_record_and_the_scanner_spell_the_merge_request_one_way(self) -> None:
        ingest(delivered(pipeline_webhook()))
        persist_agent_actions(dispatch(MyPrsScanner(host=FakeCodeHost(user="alice", my_prs=[LIST_ENTRY])).scan()))

        assert list(RedMrFixAttempt.objects.values_list("pr_url", flat=True)) == [MR_URL]
        assert len(self.fix_tasks()) == 1


def branch_pipeline_webhook(*, ref: str = "feature", tag: bool = False) -> dict[str, Any]:
    """A GitLab pipeline hook for a push pipeline: GitLab sends ``merge_request: null`` and names only the branch."""
    return {
        "object_kind": "pipeline",
        "user": {"username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "object_attributes": {
            "id": 901,
            "iid": 55,
            "ref": ref,
            "tag": tag,
            "sha": HEAD,
            "before_sha": "0" * 40,
            "source": "push",
            "status": "failed",
            "detailed_status": "failed",
        },
        "merge_request": None,
    }


class TestABranchPipelineThatNamesNoMergeRequest(OwnPipelineTestCase):
    def setUp(self) -> None:
        super().setUp()
        record_pr_url(Ticket.objects.get(), MR_URL, "feature")

    def test_it_brings_the_ship_loop_forward_for_the_merge_request_shipped_from_that_branch(self) -> None:
        ingest(delivered(branch_pipeline_webhook()))

        assert "ship" in self.woken()
        assert PullRequest.objects.pipeline_poll_stands_down(slug=PROJECT, pr_id=IID, last_read=timezone.now())

    def test_a_pipeline_of_another_branch_of_a_tag_or_of_another_project_wakes_no_loop(self) -> None:
        other_project = {**branch_pipeline_webhook(), "project": {"id": 102, "path_with_namespace": "team/other"}}
        no_sha = branch_pipeline_webhook()
        no_sha["object_attributes"] = {**no_sha["object_attributes"], "id": 902, "sha": None}
        unnamed = [branch_pipeline_webhook(ref=""), {**branch_pipeline_webhook(), "project": "team/project"}]
        refused = (branch_pipeline_webhook(ref="other"), branch_pipeline_webhook(tag=True), other_project, no_sha)
        for payload in (*refused, *unnamed):
            ingest(delivered(payload))

        assert (self.woken(), self.forge.reads) == (set(), [])

    def test_a_merge_request_ref_is_never_read_as_a_branch(self) -> None:
        record_pr_url(Ticket.objects.get(), MR_URL, f"refs/merge-requests/{IID}/head")

        ingest(delivered(branch_pipeline_webhook(ref=f"refs/merge-requests/{IID}/head")))

        assert self.woken() == set()
