"""The box probe's agent-isolation row says what the self-check found from inside a real run pod, and never more."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.agent_sandbox.dispatch import SlotSeats
from teatree.agent_sandbox.probe import CHECK, GRANT_CHECK, agent_isolation_row, agent_sandbox_rows, grant_delivery_row
from teatree.box_probe.box_probe_rows import State
from teatree.core.models import Session, Task, Ticket
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.ops.models import RunGrantDelivery
from tests._agent_sandbox_job_kit import running_pods
from tests._control_plane import enter_control_plane, measured_places

pytestmark = pytest.mark.django_db


def _self_check(script: str) -> dict[str, tuple[str, ...]]:
    return {"self-check": (sys.executable, "-c", script)}


@contextmanager
def _a_pod_that_answers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, script: str) -> Iterator[None]:
    with running_pods(tmp_path, monkeypatch, targets=_self_check(script)) as cluster:
        monkeypatch.setenv("FACTORY_AGENT_WORKSPACES_ROOT", str(cluster.slot.config.cwd_root))
        yield


@pytest.fixture
def clean_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    with _a_pod_that_answers(monkeypatch, tmp_path, "print('OK one'); print('OK two: a detail')"):
        yield


class TestWhereThereAreNoSlots:
    def test_a_reader_cannot_launch_a_run_to_probe_the_worker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(ROLE_SETTING, Role.ADMIN.value)

        row = agent_isolation_row()

        assert row.state is State.WARN
        assert "only the worker" in row.detail

    def test_seats_that_are_all_held_warn_that_no_verdict_was_reached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)
        measured_places(monkeypatch, 1)
        monkeypatch.setenv("FACTORY_AGENT_RUN_WAIT_SECONDS", "0")
        assert SlotSeats.promise("push:0", lease_seconds=600)

        row = agent_isolation_row()

        assert row.state is State.WARN
        assert "no idle sandbox slot" in row.detail


class TestTheVerdictOfTheSelfCheckRunInsideASlot:
    @pytest.mark.integration
    def test_the_probe_checks_the_serving_generations_bridge(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        generation = "2" * 40
        script = (
            "import os; expected='/run/factory-agent-bridge/g/' + '2'*40; "
            "print('OK generation bridge' if os.environ.get('FACTORY_AGENT_BRIDGE_DIR') == expected "
            "else 'RED wrong generation bridge')"
        )
        with _a_pod_that_answers(monkeypatch, tmp_path, script):
            monkeypatch.setenv("FACTORY_GENERATION", generation)
            monkeypatch.delenv("FACTORY_AGENT_BRIDGE_DIR", raising=False)

            row = agent_isolation_row()

        assert row.state is State.OK

    @pytest.mark.usefixtures("clean_slot")
    def test_a_slot_whose_every_check_passes_is_ok_and_says_how_many_it_ran(self) -> None:
        row = agent_isolation_row()

        assert (row.check, row.state, row.detail) == (CHECK, State.OK, "2 checks passed inside a run pod")

    def test_each_failed_check_is_named_with_its_detail_and_the_passing_ones_are_left_out(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        script = "import sys; print('OK a fine'); print('RED control database unreadable: readable: /x'); sys.exit(1)"
        with _a_pod_that_answers(monkeypatch, tmp_path, script):
            row = agent_isolation_row()

        assert row.state is State.RED
        assert row.detail == "a run pod control database unreadable: readable: /x"

    @pytest.mark.parametrize(
        ("script", "why"),
        [
            ("import sys; sys.exit(1)", "a self-check that crashed before any verdict"),
            ("pass", "a clean exit that checked nothing"),
            ("print('OK x'); import sys; sys.exit(3)", "a pass line followed by a failing exit status"),
        ],
    )
    def test_anything_short_of_a_complete_clean_run_is_a_warning_never_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, script: str, why: str
    ) -> None:
        with _a_pod_that_answers(monkeypatch, tmp_path, script):
            row = agent_isolation_row()

        assert row.state is State.WARN, why
        assert "no verdict" in row.detail


def _task(number: int = 671) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://example.test/work_items/{number}")
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")


def _row(
    task: Task, outcome: RunGrantDelivery.Outcome, *, hours_old: float = 0, delivered_hours_old: float | None = None
) -> RunGrantDelivery:
    row = RunGrantDelivery.objects.create(task=task, outcome=outcome)
    now = timezone.now()
    delivered_at = None if delivered_hours_old is None else now - timedelta(hours=delivered_hours_old)
    RunGrantDelivery.objects.filter(pk=row.pk).update(
        recorded_at=now - timedelta(hours=hours_old), delivered_at=delivered_at
    )
    row.refresh_from_db()
    return row


def _utc_clock(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%H:%M} UTC"


@pytest.mark.django_db
class TestTheGrantRow:
    @pytest.mark.parametrize(
        "outcome", [RunGrantDelivery.Outcome.NOT_DELIVERED, RunGrantDelivery.Outcome.RAN_WITHOUT_GRANT]
    )
    def test_one_defective_dispatch_in_the_last_day_is_red_and_names_its_task(
        self, outcome: RunGrantDelivery.Outcome
    ) -> None:
        task = _task()
        _row(task, outcome, hours_old=23)

        row = grant_delivery_row()

        assert (row.check, row.state) == (GRANT_CHECK, State.RED)
        assert str(task.pk) in row.detail

    def test_the_tasks_named_are_the_five_most_recent_defects_newest_first_not_the_highest_task_ids(self) -> None:
        tasks = [_task(number) for number in range(1, 7)]
        for hours_old, task in zip([3, 1, 5, 2, 4, 6], tasks, strict=True):
            _row(task, RunGrantDelivery.Outcome.RAN_WITHOUT_GRANT, hours_old=hours_old)
        newest_five_first = [tasks[1], tasks[3], tasks[0], tasks[4], tasks[2]]

        row = grant_delivery_row()

        assert row.detail.endswith("tasks " + ", ".join(str(task.pk) for task in newest_five_first))

    def test_a_defect_older_than_a_day_is_not_counted(self) -> None:
        _row(_task(), RunGrantDelivery.Outcome.RAN_WITHOUT_GRANT, hours_old=25)

        assert grant_delivery_row().state is State.OK

    def test_a_delivery_newer_than_the_newest_wait_is_ok_and_the_delivered_are_counted(self) -> None:
        task = _task()
        _row(task, RunGrantDelivery.Outcome.DEFERRED, hours_old=3)
        _row(task, RunGrantDelivery.Outcome.DELIVERED, hours_old=1)

        row = grant_delivery_row()

        assert row.state is State.OK
        assert "1 dispatch" in row.detail

    def test_a_wait_newer_than_the_newest_delivery_is_red_and_names_both_times(self) -> None:
        task = _task()
        delivered = _row(task, RunGrantDelivery.Outcome.DELIVERED, hours_old=3)
        waited = _row(task, RunGrantDelivery.Outcome.DEFERRED, hours_old=1)

        row = grant_delivery_row()

        assert row.state is State.RED
        assert row.detail == (
            f"the newest wait for a grant ({_utc_clock(waited.recorded_at)}) is after the newest delivery "
            f"({_utc_clock(delivered.recorded_at)}): grants stopped arriving"
        )

    def test_a_delivery_counts_from_its_delivered_time_not_its_mint_time(self) -> None:
        task = _task()
        _row(task, RunGrantDelivery.Outcome.DELIVERED, hours_old=3, delivered_hours_old=0.5)
        _row(task, RunGrantDelivery.Outcome.DEFERRED, hours_old=1)

        assert grant_delivery_row().state is State.OK

    def test_a_recent_delivery_of_an_older_mint_is_counted(self) -> None:
        task = _task()
        _row(task, RunGrantDelivery.Outcome.DELIVERED, hours_old=25, delivered_hours_old=0.5)
        _row(task, RunGrantDelivery.Outcome.DEFERRED, hours_old=1)

        row = grant_delivery_row()

        assert row.state is State.OK
        assert "1 dispatches delivered" in row.detail

    def test_dispatches_that_only_waited_for_a_grant_in_the_last_day_are_red(self) -> None:
        task = _task()
        _row(task, RunGrantDelivery.Outcome.DEFERRED, hours_old=2)
        _row(task, RunGrantDelivery.Outcome.DEFERRED, hours_old=1)

        row = grant_delivery_row()

        assert row.state is State.RED
        assert row.detail.startswith("2 dispatch(es) in 24h waited for a grant and none was delivered")

    def test_a_wait_older_than_a_day_is_not_counted(self) -> None:
        _row(_task(), RunGrantDelivery.Outcome.DEFERRED, hours_old=25)

        assert grant_delivery_row().state is State.OK

    def test_the_box_probe_lists_both_agent_rows(self) -> None:
        assert [row.check for row in agent_sandbox_rows()] == [CHECK, GRANT_CHECK]
