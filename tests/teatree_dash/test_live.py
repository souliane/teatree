"""The live-work view: what the factory is executing right now.

The board renders ticket FSM state, which is a lagging view — it answers "where did
work get to", never "is anything running at this moment". Five pages existed and none
of them answered the question an operator asks most often about an autonomous system,
so the only way to learn what was in flight was to open the database by hand.

Every panel here is a rendering of state that is ALREADY recorded: running work is a
task whose run holds a live claim, the queue is ``Task.status``, a loop's
refusal is the very string the live tick's admission gate produces, and the skill
bundle is the ``skills_loaded`` the dispatch persisted. Nothing is re-derived at
render time — a re-derivation would report today's answer for yesterday's dispatch,
which is exactly the fault the skills panel exists to expose.
"""

# test-path: cross-cutting — one page over attempts, tasks and the loop registry

import datetime as dt
from collections.abc import Callable
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.dash.live import LIVE_OUTCOME_ROWS, build_live_view
from teatree.dash.views.base import NAV_ITEMS
from tests.factories import TaskFactory, TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

State = Ticket.State
_SECRET = "hunter2-live-view-token"
_LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}


def _running(*, lease_left: dt.timedelta = dt.timedelta(minutes=5), **kwargs: object) -> TaskAttempt:
    """A task whose run holds its claim, and the attempt its last turn recorded when that turn ended."""
    ticket = TicketFactory(state=State.WORK_STARTED, short_description="live subject")
    now = timezone.now()
    task = TaskFactory(
        ticket=ticket,
        phase="coding",
        status=Task.Status.CLAIMED,
        claimed_at=now - dt.timedelta(hours=1),
        lease_expires_at=now + lease_left,
    )
    return TaskAttempt.objects.create(task=task, **{"ended_at": now - dt.timedelta(minutes=50), **kwargs})


class RunningReadFailureTestCase(TransactionTestCase):
    def test_running_sessions_report_a_read_failure_distinct_from_an_empty_queue(self) -> None:
        user = get_user_model().objects.create_user("dash-running-read", is_staff=True)
        self.client.force_login(user)
        url = reverse("dash:live_body")

        def fail_running_read(execute: Callable[..., object], sql: str, params: object, *args: object) -> object:
            if '"current_attempt_id"' in sql:
                return execute("SELECT * FROM missing_running_sessions", None, *args)
            return execute(sql, params, *args)

        with connection.execute_wrapper(fail_running_read):
            unavailable = self.client.get(url, **_LOOPBACK)

        self.assertContains(unavailable, "Running sessions could not be read.")
        self.assertNotContains(unavailable, "No agent is working right now")
        self.assertNotContains(unavailable, "missing_running_sessions")
        self.assertContains(unavailable, "Nothing waits")
        self.assertContains(unavailable, "Finished lately")

        empty = self.client.get(url, **_LOOPBACK)
        self.assertContains(empty, "No agent is working right now")
        self.assertNotContains(empty, "Running sessions could not be read.")


class RunningWorkIsVisibleTestCase(TestCase):
    def test_the_nav_offers_the_live_page(self) -> None:
        assert ("dash:live", "Live") in NAV_ITEMS

    def test_a_task_whose_run_holds_its_claim_is_running_though_its_last_attempt_ended(self) -> None:
        attempt = _running(model="claude-opus-4-8", lane=TaskAttempt.Lane.SUBSCRIPTION)
        running = build_live_view().running
        assert running
        row = running[0]
        assert row.phase == "coding"
        assert row.short_description == "live subject"
        assert row.model == "claude-opus-4-8"
        assert row.elapsed == "1h", "a running task reports how long its run has been going"
        assert row.task_id == attempt.task_id

    def test_a_reclaimed_task_does_not_show_the_previous_attempt_as_running(self) -> None:
        now = timezone.now()
        attempt = _running(
            started_at=now - dt.timedelta(hours=3),
            ended_at=now - dt.timedelta(hours=2),
            model="previous-model",
            agent_session_id="previous-session",
        )

        response = self.client.get(reverse("dash:live_body"), **_LOOPBACK)

        self.assertContains(response, f'id="running-{attempt.task_id}"')
        self.assertNotContains(response, "previous-model")
        self.assertNotContains(response, reverse("dash:transcript", args=["previous-session"]))

    def test_a_claim_whose_lease_ran_out_is_not_running(self) -> None:
        _running(lease_left=-dt.timedelta(minutes=1))
        assert build_live_view().running == ()

    def test_an_attempt_left_open_with_no_live_claim_is_not_running(self) -> None:
        TaskAttempt.objects.create(task=TaskFactory(phase="coding", status=Task.Status.FAILED), ended_at=None)
        assert build_live_view().running == ()

    def test_the_page_names_the_running_ticket(self) -> None:
        _running()
        body = self.client.get(reverse("dash:live"), **_LOOPBACK).content.decode()
        assert "live subject" in body


class QueueDepthIsVisibleTestCase(TestCase):
    def test_pending_and_claimed_are_counted_apart(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED)
        TaskFactory(ticket=ticket, phase="coding", status=Task.Status.PENDING)
        TaskFactory(ticket=ticket, phase="testing", status=Task.Status.PENDING)
        TaskFactory(ticket=ticket, phase="reviewing", status=Task.Status.CLAIMED)
        view = build_live_view()
        assert view.pending_count == 2
        assert view.claimed_count == 1

    def test_a_terminal_task_is_in_neither_count(self) -> None:
        TaskFactory(ticket=TicketFactory(state=State.WORK_STARTED), phase="coding", status=Task.Status.COMPLETED)
        view = build_live_view()
        assert (view.pending_count, view.claimed_count) == (0, 0)

    def test_work_that_runs_is_not_listed_as_waiting_too(self) -> None:
        running = _running().task
        waiting = TaskFactory(ticket=TicketFactory(state=State.WORK_STARTED), phase="testing")

        assert [row.task_id for row in build_live_view().queued] == [waiting.pk]
        body = self.client.get(reverse("dash:live_body"), **_LOOPBACK).content.decode()
        assert (f'id="running-{running.pk}"' in body, f'id="queued-{running.pk}"' in body) == (True, False)

    def test_the_queue_names_what_is_next(self) -> None:
        TaskFactory(ticket=TicketFactory(state=State.WORK_STARTED), phase="shipping", status=Task.Status.PENDING)
        assert [row.phase for row in build_live_view().queued] == ["shipping"]


class RecentOutcomesTailTestCase(TestCase):
    def test_a_finished_attempt_appears_in_the_tail(self) -> None:
        # ``outcome`` is derived from exit_code + error on save, never set directly.
        _running(ended_at=timezone.now(), exit_code=0)
        assert [row.outcome for row in build_live_view().outcomes] == ["Success"]

    def test_the_tail_is_bounded(self) -> None:
        ticket = TicketFactory(state=State.WORK_STARTED)
        task = TaskFactory(ticket=ticket, phase="coding")
        now = timezone.now()
        TaskAttempt.objects.bulk_create(
            TaskAttempt(task=task, ended_at=now, exit_code=0) for _ in range(LIVE_OUTCOME_ROWS + 5)
        )
        assert len(build_live_view().outcomes) == LIVE_OUTCOME_ROWS

    def test_a_park_is_marked_as_one_so_a_park_storm_is_visible(self) -> None:
        _running(ended_at=timezone.now(), error="limit_parked: usage window exhausted", park_repeats=12)
        row = build_live_view().outcomes[0]
        assert row.parked
        assert row.park_repeats == 12


class SkillBundleIsVisiblePerTaskTestCase(TestCase):
    """The resolved bundle the dispatch RAN with, and an empty one as a fault."""

    def test_a_running_row_carries_the_bundle_the_dispatch_recorded(self) -> None:
        _running(skills_loaded=["t3:code", "t3:rules"])
        running = build_live_view().running
        assert running
        row = running[0]
        assert row.skills == ("t3:code", "t3:rules")
        assert not row.skills_fault

    def test_a_agent_runner_that_recorded_no_bundle_reads_as_a_fault(self) -> None:
        _running(skills_loaded=[])
        running = build_live_view().running
        assert running
        assert running[0].skills_fault

    def test_the_page_states_the_fault_rather_than_rendering_blank(self) -> None:
        _running(skills_loaded=[])
        body = self.client.get(reverse("dash:live"), **_LOOPBACK).content.decode()
        assert "no skills recorded" in body

    def test_the_page_shows_each_running_tasks_skills(self) -> None:
        _running(skills_loaded=["t3:code"])
        body = self.client.get(reverse("dash:live"), **_LOOPBACK).content.decode()
        assert "t3:code" in body


class LiveViewIsPolledSafelyTestCase(TestCase):
    def test_the_body_fragment_answers_on_its_own(self) -> None:
        _running()
        assert self.client.get(reverse("dash:live_body"), **_LOOPBACK).status_code == 200

    def test_the_shell_keeps_its_heading_skip_link_and_labelled_nav(self) -> None:
        body = self.client.get(reverse("dash:live"), **_LOOPBACK).content.decode()
        assert "<h1" in body
        assert 'class="ac-skip"' in body
        assert 'aria-label="Main"' in body


class NoConfiguredSecretReachesTheLiveResponseTestCase(TestCase):
    """The live page renders dispatch facts, never an attempt's free-text error body."""

    def setUp(self) -> None:
        rules = patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([_SECRET], []))
        rules.start()
        self.addCleanup(rules.stop)

    def test_a_running_attempts_error_body_is_not_echoed(self) -> None:
        _running(error=f"auth failed with {_SECRET}")
        assert _SECRET not in self.client.get(reverse("dash:live"), **_LOOPBACK).content.decode()

    def test_a_finished_attempts_error_body_is_not_echoed(self) -> None:
        _running(ended_at=timezone.now(), error=f"crashed carrying {_SECRET}")
        assert _SECRET not in self.client.get(reverse("dash:live"), **_LOOPBACK).content.decode()


class LiveViewIsBoundedTestCase(TestCase):
    def test_the_generated_at_stamp_is_present_so_a_frozen_page_is_obvious(self) -> None:
        assert isinstance(build_live_view().generated_at, dt.datetime)
