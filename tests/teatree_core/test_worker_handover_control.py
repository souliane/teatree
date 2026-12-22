import os
import select
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.agents.runner_interruption import _record_checkpoint
from teatree.core.management.commands.worker import STANDBY_ENV
from teatree.core.models import ConfigSetting, Session, Task, Ticket, WorkerGeneration
from teatree.core.models.task_claim import drive_claim
from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE
from teatree.utils import singleton as singleton_module
from teatree.utils.singleton import flock_is_held, worker_locks, worker_successor_lock_path
from tests._pid_namespace import pin_pid_namespace
from tests._real_core_kit import isolated_env

N = "1" * 40
NEXT = "2" * 40


class TestWorkerHandoverControl(TestCase):
    @pytest.fixture(autouse=True)
    def locks(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.environment = monkeypatch
        data = tmp_path / "data"
        data.mkdir()
        monkeypatch.setattr(singleton_module, "DATA_DIR", data)
        pin_pid_namespace(tmp_path / "proc", monkeypatch, namespace="pid:[test-kernel]")
        monkeypatch.setenv("T3_WORKER_HEALTH_DIR", str(tmp_path / "health"))

    def command(self, action: str, **kwargs: str) -> str:
        output = StringIO()
        call_command("worker_handover", action, current=N, candidate=NEXT, stdout=output, **kwargs)
        return output.getvalue()

    def prepare(self) -> None:
        WorkerGeneration.objects.boot(N)
        self.command("prepare")
        WorkerGeneration.objects.get(sha=N).begin_drain(deadline=timezone.now() + timedelta(hours=1))

    def claimed_task(self) -> Task:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker-N", lease_seconds=900)
        return task

    def test_prepare_fences_a_claim_racing_the_task_snapshot(self) -> None:
        WorkerGeneration.objects.boot(N)
        self.environment.setenv("FACTORY_GENERATION", N)
        initial = self.claimed_task()
        ticket = Ticket.objects.create(overlay="t3-teatree")
        racing = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        set_value = ConfigSetting.objects.set_value
        blocked = []

        def claim_after_snapshot(key: str, value: object, **kwargs: object) -> None:
            # Keep the deploy gate real; the fleet's off preset is unrelated to this race.
            with patch("teatree.core.managers_task_claim._fleet_admission_refusal", return_value=""):
                claimed = Task.objects.filter(pk=racing.pk).claim_next_pending(
                    claimed_by="racing-worker-N", lease_seconds=900
                )
            if claimed is None:
                blocked.append(racing.pk)
            set_value(key, value, **kwargs)

        with patch.object(ConfigSetting.objects, "set_value", side_effect=claim_after_snapshot):
            self.command("prepare")

        assert blocked == [racing.pk], "N admitted a claim after the report's snapshot"
        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.DRAINING
        record = ConfigSetting.objects.get(key=f"worker_handover:{NEXT}").value
        assert record["tasks"] == [initial.pk]
        deadline = WorkerGeneration.objects.get(sha=N).drain_deadline
        assert deadline is not None
        assert 0 < (deadline - timezone.now()).total_seconds() <= 600

    def test_retried_prepare_keeps_the_first_task_list_schema_and_deadline(self) -> None:
        WorkerGeneration.objects.boot(N)
        self.environment.setenv("FACTORY_GENERATION", N)
        task = self.claimed_task()
        self.command("prepare")
        record = ConfigSetting.objects.get(key=f"worker_handover:{NEXT}")
        first = record.value
        deadline = WorkerGeneration.objects.get(sha=N).drain_deadline
        task.park(not_before=timezone.now() + timedelta(minutes=5))

        with patch("teatree.core.worker_handover.applied_migrations", return_value=["core.new_after_prepare"]):
            self.command("prepare")
            with pytest.raises(CommandError, match=r"core\.new_after_prepare"):
                self.command("check-schema")

        record.refresh_from_db()
        assert record.value == first
        assert first["tasks"] == [task.pk]
        assert WorkerGeneration.objects.get(sha=N).drain_deadline == deadline

    def test_snapshot_reports_an_expired_executing_claim_before_and_after_takeover(self) -> None:
        WorkerGeneration.objects.boot(N)
        self.environment.setenv("FACTORY_GENERATION", N)
        task = self.claimed_task()
        Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(minutes=5))

        with drive_claim(task):
            self.command("prepare")
            _record_checkpoint(task, checkpoint="deploy hand-over", usage=None)
        before = self.command("status")
        WorkerGeneration.objects.hand_over(NEXT)
        after = self.command("status")

        assert f"parked: pk={task.pk}\t" in before
        assert f"parked: pk={task.pk}\t" in after

    def test_standby_acknowledges_a_generation_that_already_holds_all_locks(self) -> None:
        self.prepare()
        WorkerGeneration.objects.hand_over(NEXT)
        self.environment.setenv("FACTORY_GENERATION", NEXT)

        with worker_locks():
            self.command("standby")

        assert WorkerGeneration.objects.state_of(NEXT) == WorkerGeneration.State.ACTIVE

    def test_quiescing_a_starting_candidate_fences_its_racing_activation(self) -> None:
        self.prepare()

        output = self.command("quiesce-candidate")
        successor = WorkerGeneration.objects.hand_over(NEXT)

        assert output.strip() == "candidate_state=failed"
        assert successor.state == WorkerGeneration.State.FAILED
        assert "before activation" in successor.failure_reason
        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.DRAINING

    def test_quiescing_an_active_candidate_closes_claims_and_preserves_its_drain_deadline(self) -> None:
        self.prepare()
        WorkerGeneration.objects.hand_over(NEXT)

        output = self.command("quiesce-candidate")
        successor = WorkerGeneration.objects.get(sha=NEXT)
        self.command("quiesce-candidate")
        repeated = WorkerGeneration.objects.get(sha=NEXT)

        assert output.strip() == "candidate_state=draining"
        assert successor.state == WorkerGeneration.State.DRAINING
        assert successor.drain_deadline is not None
        assert successor.drain_deadline > timezone.now()
        assert repeated.drain_deadline == successor.drain_deadline
        assert repeated.drain_requested_at == successor.drain_requested_at

    def test_resuming_a_quiesced_candidate_makes_it_claim_again_and_leaves_the_predecessor_yielded(self) -> None:
        self.prepare()
        WorkerGeneration.objects.hand_over(NEXT)
        self.command("quiesce-candidate")

        output = self.command("resume-candidate")
        with CaptureQueriesContext(connection) as repeated:
            again = self.command("resume-candidate")

        assert output.strip() == again.strip() == "candidate_state=active"
        assert WorkerGeneration.objects.claim_refusing_state(NEXT) == ""
        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.RETIRED
        assert [query["sql"] for query in repeated.captured_queries if not query["sql"].startswith("SELECT")] == []

    def test_abort_before_takeover_reopens_the_predecessor_and_fails_the_candidate(self) -> None:
        self.prepare()

        self.command("abort", reason="park refused for task 42: open tool call")

        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.ACTIVE
        candidate = WorkerGeneration.objects.get(sha=NEXT)
        assert candidate.state == WorkerGeneration.State.FAILED
        assert "task 42" in candidate.failure_reason

    def test_abort_after_takeover_reinstates_without_claiming_before_lock_acquisition(self) -> None:
        self.prepare()
        WorkerGeneration.objects.hand_over(NEXT)

        self.command("abort", reason="candidate readiness failed")

        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.STARTING
        assert WorkerGeneration.objects.state_of(NEXT) == WorkerGeneration.State.FAILED

    def test_reinstate_after_a_whole_stack_deploy_lets_the_displaced_predecessor_boot_again(self) -> None:
        WorkerGeneration.objects.boot(N)
        WorkerGeneration.objects.get(sha=N).begin_drain(deadline=timezone.now() + timedelta(hours=1))
        WorkerGeneration.objects.get(sha=N).resume()
        WorkerGeneration.objects.hand_over(NEXT)
        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.FAILED

        self.command("reinstate", reason="the whole-stack deploy failed")

        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.STARTING
        candidate = WorkerGeneration.objects.get(sha=NEXT)
        assert candidate.state == WorkerGeneration.State.FAILED
        assert "whole-stack deploy failed" in candidate.failure_reason
        WorkerGeneration.objects.hand_over(N)
        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.ACTIVE

    def test_reinstate_needs_no_prepared_hand_over_and_leaves_a_live_predecessor_alone(self) -> None:
        WorkerGeneration.objects.boot(N)

        self.command("reinstate", reason="the whole-stack deploy failed")

        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.ACTIVE
        assert not WorkerGeneration.objects.for_sha(NEXT).exists() or (
            WorkerGeneration.objects.state_of(NEXT) != WorkerGeneration.State.ACTIVE
        )

    def test_schema_advance_refuses_hand_back_and_names_every_applied_migration(self) -> None:
        self.prepare()
        WorkerGeneration.objects.hand_over(NEXT)
        MigrationRecorder(connection).record_applied("core", "9998_expand_new_column")
        MigrationRecorder(connection).record_applied("core", "9999_expand_second_column")

        with pytest.raises(CommandError, match=r"9998_expand_new_column.*9999_expand_second_column.*roll forward"):
            self.command("abort", reason="candidate readiness failed")

        assert WorkerGeneration.objects.state_of(N) == WorkerGeneration.State.RETIRED
        assert WorkerGeneration.objects.state_of(NEXT) == WorkerGeneration.State.ACTIVE


class TestCompetingHandover(TransactionTestCase):
    def test_only_one_candidate_can_prepare_the_same_predecessor(self) -> None:
        WorkerGeneration.objects.boot(N)
        contender = "3" * 40
        locking_generation = Event()

        def run_contender() -> None:
            def observe(execute, sql, params, many, context):
                if "FOR UPDATE" in sql and WorkerGeneration._meta.db_table in sql:
                    locking_generation.set()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(observe):
                    call_command("worker_handover", "prepare", current=N, candidate=contender)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                WorkerGeneration.objects.select_for_update().get(sha=N)
                result = pool.submit(run_contender)
                assert locking_generation.wait(timeout=10)
                call_command("worker_handover", "prepare", current=N, candidate=NEXT)
            with pytest.raises(CommandError):
                result.result(timeout=10)

        assert WorkerGeneration.objects.state_of(contender) == ""
        assert not ConfigSetting.objects.filter(key=f"worker_handover:{contender}").exists()


def test_yield_keeps_the_predecessor_alive_until_finalization(tmp_path: Path) -> None:
    script = """
import django, threading, os

django.setup()
from teatree.core.management.commands.worker import Command
if source := os.environ.get("WORKER_COMMAND_TEST_SOURCE"):
    namespace = {"__name__": "worker_command_under_test"}
    exec(compile(open(source).read(), source, "exec"), namespace)
    Command = namespace["Command"]
class QuietWorker:
    def __init__(self): self.stopped = threading.Event()
    def request_checkpoint_stop(self): self.stopped.set()
    def run(self):
        print("running", flush=True)
        self.stopped.wait(20)
class QuietCommand(Command):
    def create_worker(self): return QuietWorker()
QuietCommand().handle()
"""

    child = subprocess.Popen(
        [sys.executable, "-u", "-c", script],
        env={
            **isolated_env(os.environ),
            KUBERNETES_HOST_VARIABLE: "10.0.0.1",
            "DJANGO_SETTINGS_MODULE": "teatree.settings",
            "FACTORY_GENERATION": "",
            "XDG_DATA_HOME": str(tmp_path / "xdg"),
            "T3_DATA_DIR": str(tmp_path / "data"),
            "T3_WORKER_HEALTH_DIR": str(tmp_path / "health"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        readable, _, _ = select.select([child.stdout], [], [], 60)
        assert readable, "worker never started"
        assert child.stdout.readline().strip() == "running", child.stderr.read() if child.poll() is not None else ""
        os.kill(child.pid, signal.SIGUSR1)
        readable, _, _ = select.select([child.stdout], [], [], 20)
        assert readable, "worker did not yield"
        assert (
            child.stdout.readline().strip() == "worker: yielded all worker locks; waiting for hand-back or retirement"
        )
        assert child.poll() is None
        os.kill(child.pid, signal.SIGTERM)
        assert child.wait(timeout=20) == 0
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
        child.stderr.close()


def test_standby_worker_stops_promptly_without_ever_claiming(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "xdg" / "teatree"
    data.mkdir(parents=True)
    monkeypatch.setattr(singleton_module, "DATA_DIR", data)
    monkeypatch.setenv("T3_WORKER_HEALTH_DIR", str(tmp_path / "health"))
    script = """
import django, os
django.setup()
from teatree.core.management.commands.worker import Command
if source := os.environ.get("WORKER_COMMAND_TEST_SOURCE"):
    namespace = {"__name__": "worker_command_under_test"}
    exec(compile(open(source).read(), source, "exec"), namespace)
    Command = namespace["Command"]
Command().handle()
"""
    with worker_locks():
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", script],
            env={
                **isolated_env(os.environ),
                KUBERNETES_HOST_VARIABLE: "10.0.0.1",
                "DJANGO_SETTINGS_MODULE": "teatree.settings",
                "FACTORY_GENERATION": "",
                "XDG_DATA_HOME": str(tmp_path / "xdg"),
                "T3_WORKER_HEALTH_DIR": str(tmp_path / "health"),
                STANDBY_ENV: "60",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 60
            slot = worker_successor_lock_path()
            while not flock_is_held("worker-successor", pid_path=slot):
                assert child.poll() is None, child.stderr.read()
                assert time.monotonic() < deadline, "candidate never reached standby"
                time.sleep(0.02)
            os.kill(child.pid, signal.SIGTERM)
            assert child.wait(timeout=3) == 0
        finally:
            child.kill()
            child.wait()
            child.stdout.close()
            child.stderr.close()
