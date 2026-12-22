"""The shared queue-stall predicate the doctor check and the dispatch-gap detector both read."""

from datetime import timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.runner_skill_staging import staged_skills_or_refusal
from teatree.core.factory.factory_signal_queries import S5Evidence, compute_s5, current_window
from teatree.core.factory.queue_stall import DEFAULT_STALL_MINUTES, read_queue_stalls, stall_minutes
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_repair_queries import phase_attempts
from teatree.skill_support import index as skill_index
from tests._unreadable_apm_manifest import unreadable_running_manifest


class StallMinutesTests(TestCase):
    def test_default(self) -> None:
        with patch.dict("os.environ", {}, clear=False) as env:
            env.pop("FACTORY_QUEUE_STALL_MINUTES", None)
            assert stall_minutes() == DEFAULT_STALL_MINUTES

    def test_override_within_bounds(self) -> None:
        with patch.dict("os.environ", {"FACTORY_QUEUE_STALL_MINUTES": "12"}):
            assert stall_minutes() == 12

    def test_invalid_or_out_of_range_override_falls_back(self) -> None:
        for raw in ("soon", "0", str(24 * 60 + 1)):
            with patch.dict("os.environ", {"FACTORY_QUEUE_STALL_MINUTES": raw}):
                assert stall_minutes() == DEFAULT_STALL_MINUTES


class ReadQueueStallsTests(TestCase):
    def _task(
        self,
        age_minutes: int,
        *,
        phase: str = "coding",
        status: str = Task.Status.PENDING,
        lease_minutes: int | None = None,
        park_lifts_in_minutes: int | None = None,
    ) -> Task:
        ticket = Ticket.objects.create(overlay="acme")
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase, status=status
        )
        lease = timezone.now() + timedelta(minutes=lease_minutes) if lease_minutes is not None else None
        lift = timezone.now() + timedelta(minutes=park_lifts_in_minutes) if park_lifts_in_minutes is not None else None
        Task.objects.filter(pk=task.pk).update(
            created_at=timezone.now() - timedelta(minutes=age_minutes), lease_expires_at=lease, not_before=lift
        )
        return task

    def _stalls(self) -> list[tuple[str, int]]:
        found = read_queue_stalls(Task.objects.filter(status=Task.Status.PENDING), now=timezone.now(), minutes=30)
        return [(stall.lane, stall.oldest_pk) for stall in found]

    def test_names_the_oldest_row_and_counts_the_set(self) -> None:
        oldest = self._task(age_minutes=50)
        self._task(age_minutes=40)

        [stall] = read_queue_stalls(Task.objects.filter(status=Task.Status.PENDING), now=timezone.now(), minutes=30)

        assert (stall.lane, stall.pending, stall.oldest_pk) == ("expensive", 2, oldest.pk)

    def test_empty_set_is_no_stall(self) -> None:
        assert read_queue_stalls(Task.objects.none(), now=timezone.now(), minutes=30) == []

    def test_a_starved_review_lane_alarms_beside_a_live_coding_claim(self) -> None:
        critic = self._task(50, phase="reviewing")
        self._task(60, status=Task.Status.CLAIMED, lease_minutes=5)

        assert self._stalls() == [("review", critic.pk)]

    def test_a_live_claim_in_the_same_lane_is_progress(self) -> None:
        self._task(50, phase="reviewing")
        self._task(60, phase="reviewing", status=Task.Status.CLAIMED, lease_minutes=5)

        assert self._stalls() == []

    def test_a_claim_whose_lease_lapsed_is_not_progress(self) -> None:
        waiting = self._task(50)
        self._task(60, status=Task.Status.CLAIMED, lease_minutes=-5)

        assert self._stalls() == [("expensive", waiting.pk)]

    def test_an_attempt_in_the_same_lane_is_progress(self) -> None:
        self._task(50, phase="reviewing")
        TaskAttempt.objects.create(task=self._task(60, phase="reviewing", status=Task.Status.COMPLETED))

        assert self._stalls() == []

    def test_an_attempt_in_another_lane_is_not_progress(self) -> None:
        critic = self._task(50, phase="reviewing")
        TaskAttempt.objects.create(task=self._task(60, status=Task.Status.COMPLETED))

        assert self._stalls() == [("review", critic.pk)]

    def test_a_due_row_still_stalls_beside_a_parked_one_in_its_lane(self) -> None:
        self._task(70, park_lifts_in_minutes=120)
        due = self._task(50)
        self._task(60, phase="reviewing", status=Task.Status.CLAIMED, lease_minutes=5)

        [stall] = read_queue_stalls(Task.objects.filter(status=Task.Status.PENDING), now=timezone.now(), minutes=30)

        assert (stall.lane, stall.pending, stall.oldest_pk) == ("expensive", 1, due.pk)

    def test_each_starved_lane_counts_only_its_own_rows(self) -> None:
        self._task(50)
        self._task(45)
        self._task(40, phase="reviewing")

        found = read_queue_stalls(Task.objects.filter(status=Task.Status.PENDING), now=timezone.now(), minutes=30)

        assert [(stall.lane, stall.pending) for stall in found] == [("expensive", 2), ("review", 1)]


class UnreadablePinsParkIsNotProgressTests(TestCase):
    def test_a_queue_parked_on_unreadable_pins_past_the_window_is_a_stall_and_burns_no_budget(self) -> None:
        tickets = [Ticket.objects.create(overlay="acme") for _ in range(2)]
        tasks = [
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
            for ticket in tickets
        ]
        Task.objects.filter(ticket__in=tickets).update(created_at=timezone.now() - timedelta(minutes=50))
        local = Path.home() / "repo-skills"
        (local / "rules").mkdir(parents=True)
        (local / "rules" / "SKILL.md").write_text("---\nname: rules\n---\n", encoding="utf-8")

        with unreadable_running_manifest(Path.home()), patch.object(skill_index, "DEFAULT_SKILLS_DIR", local):
            for task in tasks:
                staged_skills_or_refusal(task, phase="reviewing", overlay_skill_metadata={})

        now = timezone.now()
        [stall] = read_queue_stalls(Task.objects.filter(status=Task.Status.PENDING), now=now, minutes=30)
        evidence = cast("S5Evidence", compute_s5(current_window(now + timedelta(seconds=1), 7), "acme", now).evidence)
        assert stall.pending == 2
        assert all(phase_attempts(task) == [] for task in tasks)
        assert (evidence["attempts"], evidence["in_flight"]) == (0, 0)
