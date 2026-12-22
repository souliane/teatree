"""``t3 tasks retire-irrelevant``: the one-off clean-up that retires every open task the relevance rule rejects."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from tests.factories import TicketFactory
from tests.teatree_core.factory._active_phase_fixture import allow_legacy_active_duplicates

_State = Ticket.State


def _insert(ticket: Ticket, phase: str, *, status: str = Task.Status.PENDING) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    # A bulk insert sends no save signal, so the row stands as one written before admission retired such tasks.
    return Task.objects.bulk_create([Task(ticket=ticket, session=session, phase=phase, status=status)])[0]


def _run(*flags: str) -> str:
    out = StringIO()
    call_command("tasks", "retire-irrelevant", *flags, stdout=out, stderr=StringIO())
    return out.getvalue()


class RetireIrrelevantCommandTests(TestCase):
    def test_apply_retires_a_pending_testing_task_of_a_merged_ticket(self) -> None:
        stale = _insert(TicketFactory(state=_State.MERGED), "testing")

        output = _run("--apply")

        stale.refresh_from_db()
        assert stale.status == Task.Status.FAILED
        assert stale.failure_reason.startswith("superseded: ")
        assert stale.failure_reason.count("superseded: ") == 1
        assert stale.failure_kind == FailureKind.SUPERSEDED
        assert f"task {stale.pk}" in output
        assert "retired 1" in output

    def test_dry_run_lists_the_same_rows_and_changes_nothing(self) -> None:
        merged = _insert(TicketFactory(state=_State.MERGED), "testing")
        ignored = _insert(TicketFactory(state=_State.IGNORED), "coding")
        before = sorted(Task.objects.values_list("pk", "status"))

        output = _run("--dry-run")

        assert sorted(Task.objects.values_list("pk", "status")) == before
        assert Task.objects.count() == len(before)
        assert f"task {merged.pk}" in output
        assert f"task {ignored.pk}" in output
        assert "would retire 2" in output

    def test_a_claimed_row_and_a_reviewer_re_review_survive_apply(self) -> None:
        claimed = _insert(TicketFactory(state=_State.MERGED), "testing", status=Task.Status.CLAIMED)
        reviewer = TicketFactory(state=_State.REVIEW_DELIVERED, role=Ticket.Role.REVIEWER)
        re_review = _insert(reviewer, "reviewing")

        output = _run("--apply")

        claimed.refresh_from_db()
        re_review.refresh_from_db()
        assert claimed.status == Task.Status.CLAIMED
        assert re_review.status == Task.Status.PENDING
        assert f"task {claimed.pk}" in output
        assert "claimed" in output
        assert f"task {re_review.pk}" not in output

    def test_an_older_twin_is_retired_and_the_newer_one_stays_the_only_open_task(self) -> None:
        # Two pending coding rows on one plan_recorded ticket.
        allow_legacy_active_duplicates()
        ticket = TicketFactory(state=_State.PLAN_RECORDED)
        older = _insert(ticket, "coding")
        newer = _insert(ticket, "coding")

        _run("--apply")

        older.refresh_from_db()
        newer.refresh_from_db()
        assert older.status == Task.Status.FAILED
        assert f"task {newer.pk}" in older.failure_reason
        assert list(ticket.tasks.filter(status__in=Task.Status.active())) == [newer]

    def test_the_run_reports_superseded_tasks_split_by_whether_a_run_had_started(self) -> None:
        _insert(TicketFactory(state=_State.MERGED), "testing")
        ran = _insert(TicketFactory(state=_State.MERGED), "coding", status=Task.Status.FAILED)
        Task.objects.filter(pk=ran.pk).update(failure_kind=FailureKind.SUPERSEDED, failure_reason="superseded: twin")
        TaskAttempt.objects.create(task=ran, ended_at=timezone.now(), exit_code=0, cost_usd=1.0)
        crashed = _insert(TicketFactory(state=_State.CODED), "coding", status=Task.Status.FAILED)
        TaskAttempt.objects.create(task=crashed, ended_at=timezone.now(), exit_code=1, cost_usd=1.0)

        output = _run("--apply")

        assert "superseded in the last 7 days: 1 stopped before a run, 1 after a run started" in output

    def test_exactly_one_mode_is_required(self) -> None:
        _insert(TicketFactory(state=_State.MERGED), "testing")

        for flags in ((), ("--dry-run", "--apply")):
            with self.subTest(flags=flags), pytest.raises(SystemExit):
                _run(*flags)
        assert Task.objects.filter(status=Task.Status.PENDING).count() == 1
