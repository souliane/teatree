"""``t3 worker status`` keeps answering when a side read fails, because deploy.sh greps its JSON for ``running``."""

import datetime as dt
import json
import os
from unittest import mock

import django.test
from django.db.models.signals import post_save
from django.utils import timezone
from typer.testing import CliRunner

import teatree.cli.worker as worker_cli
from teatree.cli.worker import worker_app
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_pressure import QuotaSignal
from teatree.core.agent_admission import headless_admission_status, headless_capacity
from teatree.core.factory_figures import FactoryFiguresJson, read_factory_figures, withheld_figures
from teatree.core.models import FactoryFigures, Task
from teatree.core.models.usage_window_state import CHECKOUT_PARKED_PREFIX
from teatree.core.signals import _auto_enqueue_task
from teatree.loops.loop_staleness import Admission, LoopHealth
from tests._db_failure import database_failure
from tests.factories import TaskAttemptFactory, TaskFactory

runner = CliRunner()

_WEEK = 7 * 24 * 3600


def _healthy_quota() -> QuotaSignal:
    return QuotaSignal(
        fresh=True,
        all_accounts_exhausted=False,
        weekly_utilization=0.1,
        short_utilization=0.1,
        seconds_to_weekly_reset=_WEEK * 0.5,
    )


def _healthy_loop_health() -> LoopHealth:
    return LoopHealth(
        admission=Admission(mode="standard", source="default", admitted=("tickets",), admitted_total=1),
        stale=(),
        considered=1,
    )


class TestAnUnreadableDeployDrain(django.test.TestCase):
    def _status(self, *args: str) -> str:
        with (
            mock.patch.object(worker_cli, "_flock_holder_pid", return_value=4242),
            mock.patch("teatree.loops.loop_staleness.loop_health", return_value=_healthy_loop_health()),
            mock.patch("teatree.cli.worker_status.quiesce_status", side_effect=database_failure()),
        ):
            result = runner.invoke(worker_app, ["status", *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    def test_the_json_still_reports_the_worker_running(self) -> None:
        payload = json.loads(self._status("--json"))

        assert payload["running"] is True
        assert payload["quiescing"] is None

    def test_the_text_says_the_drain_is_unavailable(self) -> None:
        assert "deploy drain: unavailable (OperationalError)" in self._status()


class TestWorkerStatusShowsThePendingRows(django.test.TestCase):
    """Each PENDING row's age, lane and live denial, and a flag once it has outwaited three drain ticks."""

    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        for target, signal in (
            ("teatree.core.agent_admission.read_quota_signal", _healthy_quota()),
            (
                "teatree.core.agent_admission.read_capacity",
                Decision(4, "headroom", 20, hold=False, inputs={}),
            ),
        ):
            probe = mock.patch(target, return_value=signal)
            probe.start()
            self.addCleanup(probe.stop)

    def _pending(
        self, phase: str, *, age_minutes: int, seated: bool = False, not_before_minutes: int | None = None
    ) -> Task:
        now = timezone.now()
        task = TaskFactory.create(phase=phase)
        Task.objects.filter(pk=task.pk).update(
            created_at=now - dt.timedelta(minutes=age_minutes, seconds=30),
            admitted_at=now - dt.timedelta(minutes=1) if seated else None,
            not_before=now + dt.timedelta(minutes=not_before_minutes) if not_before_minutes is not None else None,
        )
        return task

    def _fill_the_review_lane(self) -> int:
        width = headless_capacity().count
        for _ in range(width):
            TaskFactory(
                phase="reviewing",
                status=Task.Status.CLAIMED,
                lease_expires_at=timezone.now() + dt.timedelta(hours=1),
            )
        return width

    def _fill_the_answering_lane(self) -> int:
        width = headless_capacity().count
        for _ in range(width):
            TaskFactory(
                phase="answering",
                status=Task.Status.CLAIMED,
                lease_expires_at=timezone.now() + dt.timedelta(hours=1),
            )
        return width

    def _status(self, *args: str) -> str:
        with (
            mock.patch.object(worker_cli, "_flock_holder_pid", return_value=4242),
            mock.patch("teatree.loops.loop_staleness.loop_health", return_value=_healthy_loop_health()),
        ):
            result = runner.invoke(worker_app, ["status", *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    def _rows(self) -> dict[int, dict]:
        return {row["task"]: row for row in json.loads(self._status("--json"))["pending"]}

    def test_json_reports_the_shared_occupancy(self) -> None:
        self._fill_the_answering_lane()
        admission = json.loads(self._status("--json"))["agent_admission"]
        assert admission["ceiling"] == 4
        assert admission["occupied"] == 4
        assert admission["bound"] == 20

    def test_text_reports_the_shared_occupancy(self) -> None:
        self._fill_the_answering_lane()
        line = next(line for line in self._status().splitlines() if line.startswith("agent admission:"))
        assert "measured count 4 bound 20 occupied 4" in line

    def test_json_lists_each_row_with_its_age_lane_and_why_it_waits(self) -> None:
        width = self._fill_the_review_lane()
        critic = self._pending("critic_reviewing", age_minutes=20)
        coding = self._pending("coding", age_minutes=5)
        seated = self._pending("coding", age_minutes=3, seated=True)
        parked = self._pending("coding", age_minutes=40, not_before_minutes=60)

        rows = self._rows()
        source = f"{headless_admission_status().capacity.reason}, decided by process {os.getpid()}"

        assert rows[critic.pk] == {
            "task": critic.pk,
            "phase": "critic_reviewing",
            "lane": "review",
            "age_minutes": 20,
            "reason": f"measured occupancy bound reached ({width}: {source}); " + headless_admission_status().line(),
            "stale": True,
        }
        assert (rows[coding.pk]["lane"], rows[coding.pk]["reason"]) == (
            "expensive",
            f"measured occupancy bound reached ({width}: {source}); " + headless_admission_status().line(),
        )
        assert rows[seated.pk]["reason"] == "seated, awaiting a runner"
        parked.refresh_from_db()
        assert parked.not_before.isoformat(timespec="seconds") in rows[parked.pk]["reason"]

    def test_a_probe_that_raises_is_worded_as_unmeasured_on_the_admission_line_and_on_every_pending_row(self) -> None:
        held = self._pending("coding", age_minutes=5)

        with mock.patch("teatree.core.agent_admission.read_capacity", side_effect=KeyError("pool")):
            text = self._status()
            rows = self._rows()

        line = next(line for line in text.splitlines() if line.startswith("agent admission:"))
        assert line == "agent admission: admission unmeasured (probe raised KeyError): 'pool'"
        assert "pending rows: 1" in text
        assert rows[held.pk]["reason"] == "admission unmeasured (probe raised KeyError)"

    def test_rows_come_back_in_admission_order(self) -> None:
        coding = self._pending("coding", age_minutes=50)
        critic = self._pending("critic_reviewing", age_minutes=5)

        assert [row["task"] for row in json.loads(self._status("--json"))["pending"]] == [critic.pk, coding.pk]

    def test_a_row_is_stale_only_past_three_drain_ticks(self) -> None:
        inside = self._pending("coding", age_minutes=14)
        outside = self._pending("coding", age_minutes=16)

        rows = self._rows()

        assert (rows[inside.pk]["stale"], rows[outside.pk]["stale"]) == (False, True)

    def test_a_timed_park_takes_precedence_over_a_recent_seat_in_both_reports(self) -> None:
        task = self._pending("coding", age_minutes=10, seated=True, not_before_minutes=60)
        TaskAttemptFactory(task=task, error=CHECKOUT_PARKED_PREFIX + "checkout held by the review task")
        task.refresh_from_db()
        deadline = task.not_before.isoformat(timespec="seconds")
        reason = self._rows()[task.pk]["reason"]
        assert deadline in reason and "checkout held by the review task" in reason
        assert reason in self._status()

        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - dt.timedelta(seconds=1))
        assert "checkout held by the review task" not in self._rows()[task.pk]["reason"]
        assert deadline not in self._status()

    def test_a_later_attempt_prevents_a_stale_park_reason_from_being_reported(self) -> None:
        task = self._pending("coding", age_minutes=10, not_before_minutes=60)
        TaskAttemptFactory(task=task, error=CHECKOUT_PARKED_PREFIX + "previous checkout hold")
        TaskAttemptFactory(task=task, error="ordinary attempt failure")
        task.refresh_from_db()
        reason = self._rows()[task.pk]["reason"]
        assert task.not_before.isoformat(timespec="seconds") in reason
        assert "previous checkout hold" not in reason
        assert "ordinary attempt failure" not in reason

    def test_a_parked_row_is_never_stale(self) -> None:
        parked = self._pending("coding", age_minutes=6000, not_before_minutes=60)

        assert self._rows()[parked.pk]["stale"] is False

    def test_a_lifted_park_has_waited_only_since_it_lifted(self) -> None:
        just_lifted = self._pending("coding", age_minutes=180, not_before_minutes=-5)
        long_lifted = self._pending("coding", age_minutes=180, not_before_minutes=-20)

        rows = self._rows()

        assert (rows[just_lifted.pk]["stale"], rows[long_lifted.pk]["stale"]) == (False, True)

    def test_the_text_flags_a_stale_row_and_the_exit_code_stays_zero(self) -> None:
        stale = self._pending("coding", age_minutes=40)
        self._pending("coding", age_minutes=2)

        out = self._status()

        assert f"pending rows: 2, oldest TODO-{stale.pk} coding 40m" in out
        assert [line for line in out.splitlines() if line.startswith("STALE")] == [
            f"STALE  TODO-{stale.pk} coding (expensive lane) pending 40m: admissible: the next walk admits it"
        ]

    def test_the_text_caps_the_stale_lines_to_the_oldest_ten_and_counts_the_rest(self) -> None:
        for age in range(40, 52):
            self._pending("coding", age_minutes=age)

        lines = self._status().splitlines()
        shown = [line.split(" pending ")[1].split("m:")[0] for line in lines if line.startswith("STALE  TODO-")]

        assert shown == [str(age) for age in range(51, 41, -1)]
        assert "STALE  … and 2 more stale rows" in lines

    def test_the_json_lists_at_most_fifty_rows(self) -> None:
        for _ in range(51):
            self._pending("coding", age_minutes=1)

        assert len(json.loads(self._status("--json"))["pending"]) == 50

    def test_a_held_ticket_and_a_waiting_ticket_name_who_holds_them_why_and_what_releases_them(self) -> None:
        held = self._pending("coding", age_minutes=5)
        held.ticket.put_on_hold(reason="the customer asked to wait", by="an admin in the start card")
        held.ticket.save()
        waiting = self._pending("coding", age_minutes=5)
        until = timezone.now() + dt.timedelta(days=2)
        waiting.ticket.record_wait("the release freeze", until=until, set_by="the coordinator")

        rows = self._rows()

        assert rows[held.pk]["reason"] == (
            f"ticket {held.ticket_id} is on hold by an admin in the start card (the customer asked to wait); "
            "no task starts before an admin releases it"
        )
        assert rows[waiting.pk]["reason"] == (
            f"ticket {waiting.ticket_id} waits until {until.isoformat()} (the release freeze, set by the coordinator); "
            "no task starts before it"
        )

    def test_no_pending_rows_is_an_empty_list_not_an_unavailable_read(self) -> None:
        assert json.loads(self._status("--json"))["pending"] == []
        assert "pending rows: 0" in self._status()

    def test_an_unreadable_pending_read_reports_unavailable_never_an_empty_list(self) -> None:
        self._pending("coding", age_minutes=40)
        with mock.patch("teatree.core.factory.pending_waits.read_pending_waits", side_effect=database_failure()):
            text = self._status()
            payload = json.loads(self._status("--json"))

        assert "pending rows: unavailable (OperationalError)" in text
        assert payload["pending"] is None
        assert payload["running"] is True

    def test_a_seated_row_behind_a_halting_brake_names_the_brake_not_the_seat(self) -> None:
        seated = self._pending("coding", age_minutes=3, seated=True)
        exhausted = QuotaSignal(
            fresh=True,
            all_accounts_exhausted=True,
            weekly_utilization=1.0,
            short_utilization=1.0,
            seconds_to_weekly_reset=100.0,
        )
        with mock.patch("teatree.core.agent_admission.read_quota_signal", return_value=exhausted):
            reason = self._rows()[seated.pk]["reason"]

        assert "quota-exhausted" in reason


class TestWorkerStatusCarriesTheFactoryFigures(django.test.TestCase):
    def _status(self, *args: str) -> str:
        with (
            mock.patch.object(worker_cli, "_flock_holder_pid", return_value=4242),
            mock.patch("teatree.loops.loop_staleness.loop_health", return_value=_healthy_loop_health()),
        ):
            result = runner.invoke(worker_app, ["status", *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    def _publish(self) -> FactoryFiguresJson:
        now = timezone.now()
        figures = withheld_figures("seeded", measured_at=round(now.timestamp()), worker="worker-0")
        figures["seats_total"] = 6
        figures["queued"] = 7
        FactoryFigures.objects.publish("worker-0", figures, now=now)
        return figures

    def test_the_json_figures_are_what_the_mcp_tool_answers_for_the_same_row(self) -> None:
        published = self._publish()

        figures = json.loads(self._status("--json"))["figures"]

        assert figures == published
        assert figures == read_factory_figures()

    def test_a_failed_figures_read_is_null_in_the_json_and_named_in_the_text_without_costing_the_report(self) -> None:
        with mock.patch.object(FactoryFigures.objects, "newest", side_effect=database_failure()):
            payload = json.loads(self._status("--json"))
            text = self._status()

        assert payload["figures"] is None
        assert payload["running"] is True
        assert "factory figures: unavailable (OperationalError)" in text
