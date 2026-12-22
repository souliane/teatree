import os
from datetime import timedelta
from unittest.mock import Mock, patch

import httpx
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._row_lock import assert_no_row_locked


class TestRequeueWriteWindow(TransactionTestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.managers_task_claim.claim_admission_block_reason", return_value=""))
        self.task = self._failed_review_task(1)

    @staticmethod
    def _failed_review_task(number: int) -> Task:
        ticket = Ticket.objects.create(
            overlay="example",
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.WORK_STARTED,
            issue_url=f"https://gitlab.com/example/project/-/merge_requests/{number}",
            extra={"issue_title": "Review"},
        )
        return Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="review"),
            phase="review",
            status=Task.Status.FAILED,
        )

    def test_every_forge_read_leaves_every_row_free_for_another_session(self) -> None:
        for number in (2, 3):
            self._failed_review_task(number)
        reads: list[str] = []

        def forge_read(url: str) -> bool:
            assert_no_row_locked(Task._meta.db_table, Ticket._meta.db_table)
            reads.append(url)
            return True

        with patch("teatree.backends.loader.pr_is_merged_or_closed", side_effect=forge_read):
            assert requeue_transient_failed() == 0
        assert len(reads) == 3
        assert set(Task.objects.values_list("status", flat=True)) == {Task.Status.COMPLETED}
        assert set(Ticket.objects.values_list("state", flat=True)) == {Ticket.State.IGNORED}

    def test_stop_committed_during_preflight_prevents_the_write(self) -> None:
        admitted = True

        def forge_read(_url: str) -> bool:
            nonlocal admitted
            admitted = False
            return True

        with (
            patch("teatree.backends.loader.pr_is_merged_or_closed", side_effect=forge_read),
            patch(
                "teatree.core.managers_task_claim.claim_admission_block_reason",
                side_effect=lambda: "" if admitted else "stopped",
            ),
        ):
            assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert not admitted
        assert self.task.status == Task.Status.FAILED

    def test_completed_candidate_is_not_routed_after_preflight(self) -> None:
        def forge_read(_url: str) -> bool:
            Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
            return True

        with patch("teatree.backends.loader.pr_is_merged_or_closed", side_effect=forge_read):
            assert requeue_transient_failed() == 0
        assert Ticket.objects.get(pk=self.task.ticket_id).state == Ticket.State.WORK_STARTED

    def test_refused_admission_never_reads_the_forge(self) -> None:
        with (
            patch("teatree.core.managers_task_claim.claim_admission_block_reason", return_value="stopped"),
            patch("teatree.backends.loader.pr_is_merged_or_closed") as forge,
        ):
            assert requeue_transient_failed() == 0
        forge.assert_not_called()

    def test_forge_transport_runs_outside_the_guarded_window(self) -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"closed": True})

        with (
            patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"),
            httpx.Client(transport=httpx.MockTransport(respond)) as client,
            patch(
                "teatree.backends.loader.pr_is_merged_or_closed",
                side_effect=lambda _: client.get("https://example.invalid/review").json()["closed"],
            ),
        ):
            assert requeue_transient_failed() == 0
        assert len(requests) == 1
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.COMPLETED

    def test_transition_publisher_is_not_consulted_until_commit(self) -> None:
        publisher = Mock()
        observed: list[bool] = []
        publisher.has_transition_target.side_effect = lambda _: observed.append(connection.in_atomic_block) or False
        with patch("teatree.core.signals.get_reaction_publisher", return_value=publisher):
            with transaction.atomic():
                self.task.ticket.ignore()
                self.task.ticket.save()
                assert observed == []
            assert observed == [False]

    def test_a_reset_subscription_window_reopens_with_forge_io_outside_the_write_window(self) -> None:
        attempt = TaskAttempt.objects.create(task=self.task, exit_code=1, error="subscription_session: usage limit")
        anchor = timezone.now() - timedelta(hours=6)
        TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=anchor, ended_at=anchor)
        observed: list[bool] = []

        def respond(_request: httpx.Request) -> httpx.Response:
            observed.append(connection.in_atomic_block)
            return httpx.Response(200, json={"closed": False})

        with (
            patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"),
            httpx.Client(transport=httpx.MockTransport(respond)) as client,
            patch(
                "teatree.backends.loader.pr_is_merged_or_closed",
                side_effect=lambda _: client.get("https://example.invalid/review").json()["closed"],
            ),
        ):
            assert requeue_transient_failed() == 1
            assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert observed == [False]

    def test_rolled_back_transition_never_consults_the_publisher(self) -> None:
        publisher = Mock()
        with patch("teatree.core.signals.get_reaction_publisher", return_value=publisher), transaction.atomic():
            self.task.ticket.ignore()
            self.task.ticket.save()
            transaction.set_rollback(True)
        publisher.has_transition_target.assert_not_called()

    def test_a_forge_error_cannot_prevent_retiring_a_superseded_phase(self) -> None:
        Ticket.objects.filter(pk=self.task.ticket_id).update(role=Ticket.Role.AUTHOR, state=Ticket.State.SELF_REVIEWED)
        with patch(
            "teatree.backends.loader.pr_is_merged_or_closed", side_effect=httpx.ConnectError("forge unavailable")
        ):
            assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.COMPLETED
        assert "[superseded-retired]" in self.task.execution_reason

    def test_a_needed_forge_read_failure_keeps_the_task_failed(self) -> None:
        with (
            patch(
                "teatree.backends.loader.pr_is_merged_or_closed", side_effect=httpx.ConnectError("forge unavailable")
            ),
            self.assertLogs("teatree.loop.transient_requeue", "ERROR") as logged,
        ):
            assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert any("forge unavailable" in line for line in logged.output)
