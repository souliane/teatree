"""A CI that waits past twenty minutes for its first job holds new coding and pushes; reviews go on."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.db.models.signals import post_save
from django.test import TestCase, override_settings
from django.utils import timezone

import teatree.core.overlay_loader as overlay_loader_mod
from teatree.backends.github.pr_reads import enrich_pr_pipeline
from teatree.core import agent_runner as agent_runner_mod
from teatree.core.factory.ci_queue_hold import SATURATED, UNREAD, settle
from teatree.core.factory.yield_gate import start_brake_denial
from teatree.core.modelkit.dm_channel_policy import DmChannel, classify
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.signals import _auto_enqueue_task
from teatree.core.tasks import execute_task
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.types import RawAPIDict
from tests.teatree_core.conftest import IMMEDIATE_BACKEND
from tests.teatree_core.test_tasks import _MOCK_OVERLAY
from tests.teatree_loop.test_scanners import FakeCodeHost

_MR = "https://gitlab.example/org/repo/-/merge_requests/7"
_PR = "https://github.com/acme/widget/pull/8"
_SHA = "a" * 40


def _ago(minutes: int) -> str:
    return (timezone.now() - timedelta(minutes=minutes)).isoformat()


def _gitlab_mr(status: str, *, waited: int) -> RawAPIDict:
    pipeline = {"sha": _SHA, "status": status, "created_at": _ago(waited)}
    return {"iid": 7, "title": "Waits", "web_url": _MR, "sha": _SHA, "head_pipeline": pipeline}


def _github_pull(*statuses: str, waited: int) -> RawAPIDict:
    """The pull request GraphQL answer the listing enrichment reads, one check run per status."""
    runs = [
        {"__typename": "CheckRun", "name": f"job-{index}", "status": status, "checkSuite": {"createdAt": _ago(waited)}}
        for index, status in enumerate(statuses)
    ]
    rollup = {"contexts": {"pageInfo": {"hasNextPage": False}, "nodes": runs}}
    return {"headRefOid": _SHA, "commits": {"nodes": [{"commit": {"oid": _SHA, "statusCheckRollup": rollup}}]}}


class TestABusyCiQueueHoldsNewPushes(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.ticket = Ticket.objects.create(overlay="test")
        self.session = Session.objects.create(ticket=self.ticket, overlay="test")
        overlays = patch.object(overlay_loader_mod, "_discover_overlays", return_value=_MOCK_OVERLAY)
        overlays.start()
        self.addCleanup(overlays.stop)
        notify = patch("teatree.core.factory.ci_queue_hold.notify_user_outcome")
        self.notices = notify.start()
        self.addCleanup(notify.stop)

    def _scan(self, *prs: RawAPIDict) -> None:
        MyPrsScanner(host=FakeCodeHost(user="alice", my_prs=list(prs)), ci_queue=settle).scan()

    def _pending(self, phase: str) -> Task:
        return Task.objects.create(ticket=self.ticket, session=self.session, status=Task.Status.PENDING, phase=phase)

    def _told(self) -> list[str]:
        return [call.args[0] for call in self.notices.call_args_list]

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_first_job_waiting_past_twenty_minutes_holds_coding_and_a_review_still_starts(self) -> None:
        self._scan(_gitlab_mr("pending", waited=25))
        coding = self._pending("coding")
        runner = MagicMock()

        with patch.object(agent_runner_mod, "get_agent_runner", return_value=runner):
            result = execute_task.func(coding.pk, coding.phase)

        runner.assert_not_called()
        assert str(result["skipped"]).startswith(f"CI runners are busy: the CI of {_MR} has waited 25 minutes")
        assert start_brake_denial(self._pending("reviewing")) is None
        assert list(KnownIssue.objects.open().filter(kind=SATURATED).values_list("evidence_url", flat=True)) == [_MR]
        assert len(self._told()) == 1

    def test_the_hold_lifts_once_a_job_runs_and_the_admins_hear_each_change_once(self) -> None:
        shipping = self._pending("shipping")
        self._scan(_gitlab_mr("pending", waited=25))
        self._scan(_gitlab_mr("pending", waited=26))
        assert start_brake_denial(shipping) is not None

        self._scan(_gitlab_mr("running", waited=27))
        self._scan(_gitlab_mr("running", waited=28))

        assert start_brake_denial(shipping) is None
        assert not KnownIssue.objects.open().filter(kind=SATURATED).exists()
        told = self._told()
        assert len(told) == 2
        assert {
            classify(audience=call.kwargs["audience"], idempotency_key=call.kwargs["idempotency_key"])
            for call in self.notices.call_args_list
        } == {DmChannel.PUSH}
        assert told[0].startswith(f"Holding new coding and pushes. CI runners are busy: the CI of {_MR}")
        assert told[1] == "The CI queue moves again: new pushes go on."

    def test_a_wait_under_twenty_minutes_holds_nothing(self) -> None:
        self._scan(_gitlab_mr("pending", waited=5))

        assert start_brake_denial(self._pending("coding")) is None
        assert self._told() == []

    def test_a_github_head_whose_checks_all_wait_in_the_queue_holds_as_a_gitlab_one_does(self) -> None:
        hit = {"number": 8, "title": "Waits", "html_url": _PR}
        with patch("teatree.backends.github.pr_reads.pull_request", return_value=_github_pull("QUEUED", waited=30)):
            waiting = enrich_pr_pipeline(hit, token="sample-token")
        with patch(
            "teatree.backends.github.pr_reads.pull_request",
            return_value=_github_pull("IN_PROGRESS", "QUEUED", waited=30),
        ):
            running = enrich_pr_pipeline(hit, token="sample-token")

        debugging = self._pending("debugging")
        self._scan(waiting)
        held = start_brake_denial(debugging)
        self._scan(running)

        assert str(held).startswith(f"CI runners are busy: the CI of {_PR} has waited 30 minutes")
        assert start_brake_denial(debugging) is None

    def test_a_ci_waiting_for_an_approval_or_a_resource_rather_than_a_runner_holds_nothing(self) -> None:
        hit = {"number": 8, "title": "Waits", "html_url": _PR}
        with patch("teatree.backends.github.pr_reads.pull_request", return_value=_github_pull("WAITING", waited=30)):
            approval = enrich_pr_pipeline(hit, token="sample-token")

        self._scan(approval, _gitlab_mr("waiting_for_resource", waited=30))

        assert start_brake_denial(self._pending("coding")) is None
        assert not KnownIssue.objects.open().filter(kind=SATURATED).exists()

    def test_a_ci_nobody_could_read_holds_nothing_and_is_reported(self) -> None:
        unread = {"iid": 9, "title": "Unread", "web_url": _MR.replace("/7", "/9"), "sha": "b" * 40}

        self._scan(unread)

        assert start_brake_denial(self._pending("coding")) is None
        reported = KnownIssue.objects.open().filter(kind=UNREAD).values_list("evidence_url", flat=True)
        assert list(reported) == [unread["web_url"]]
