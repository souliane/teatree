import os
from datetime import datetime, timedelta
from pathlib import Path

from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

from teatree.core.admission.generation_admission import handover_key
from teatree.core.loop_lease_liveness import namespace_is_proven
from teatree.core.models import ConfigSetting, Task, WorkerGeneration
from teatree.generation import current_generation
from teatree.git_sha import is_full_git_sha
from teatree.loop.drain import DEFAULT_DRAIN_TIMEOUT_SECONDS
from teatree.utils.singleton import (
    WORKER_SINGLETON,
    WORKER_SUCCESSOR_SINGLETON,
    default_pid_path,
    flock_is_held,
    pid_alive,
    read_holder,
    worker_control_lock_path,
    worker_successor_lock_path,
)


class HandoverRefusedError(RuntimeError):
    pass


def applied_migrations() -> list[str]:
    return sorted(f"{app}.{name}" for app, name in MigrationRecorder(connection).applied_migrations())


class WorkerHandover:
    def __init__(self, current: str, candidate: str) -> None:
        if not is_full_git_sha(current) or not is_full_git_sha(candidate) or current == candidate:
            msg = "hand-over needs different full 40-hex current and candidate generations"
            raise HandoverRefusedError(msg)
        self.current = current
        self.candidate = candidate
        self.key = handover_key(candidate)

    def _record(self, *, since: datetime | None = None) -> ConfigSetting:
        records = ConfigSetting.objects.filter(scope="", key=self.key)
        if since is not None:
            records = records.filter(updated_at__gte=since)
        row = records.first()
        if row is None or not isinstance(row.value, dict) or row.value.get("current") != self.current:
            msg = "no prepared hand-over records this predecessor and its applied schema"
            raise HandoverRefusedError(msg)
        return row

    def prepare(self, *, timeout: int = DEFAULT_DRAIN_TIMEOUT_SECONDS) -> None:
        with transaction.atomic():
            predecessor = WorkerGeneration.objects.select_for_update().filter(sha=self.current).first()
            if predecessor and predecessor.state == WorkerGeneration.State.DRAINING and predecessor.drain_requested_at:
                candidate = (
                    WorkerGeneration.objects.for_sha(self.candidate)
                    .filter(state=WorkerGeneration.State.STARTING)
                    .first()
                )
                if candidate:
                    self._record(since=max(predecessor.drain_requested_at, candidate.started_at))
                    return
            if predecessor is None or predecessor.state != WorkerGeneration.State.ACTIVE:
                msg = f"predecessor {self.current} is not ACTIVE"
                raise HandoverRefusedError(msg)
            WorkerGeneration.objects.register(self.candidate)
            # The generation fence and snapshot commit together: a racing claim
            # either precedes this transaction and is recorded, or is refused.
            predecessor.begin_drain(deadline=timezone.now() + timedelta(seconds=timeout))
            ConfigSetting.objects.set_value(
                self.key,
                {
                    "current": self.current,
                    "migrations": applied_migrations(),
                    "tasks": list(
                        Task.objects.filter(status=Task.Status.CLAIMED, claimed_generation=self.current)
                        .order_by("pk")
                        .values_list("pk", flat=True)
                    ),
                },
            )

    def status(self) -> list[str]:
        record = self._record().value
        candidate = WorkerGeneration.objects.for_sha(self.candidate).first()
        lines = [
            f"current_state={WorkerGeneration.objects.state_of(self.current)}",
            f"candidate_state={candidate.state if candidate is not None else ''}",
            f"activated_at={candidate.activated_at.isoformat() if candidate and candidate.activated_at else ''}",
        ]
        for task in Task.objects.filter(pk__in=record.get("tasks", [])).order_by("pk"):
            attempt = task.attempts.parks().order_by("-pk").first()
            if attempt is not None:
                reason = " ".join(attempt.error.split())
                eligible = task.not_before.isoformat() if task.not_before else "immediate"
                lines.append(f"parked: pk={task.pk}\treason={reason}\tnext-eligible={eligible}")
        return lines

    @staticmethod
    def _holder(path: Path, name: str) -> int:
        record = read_holder(path)
        if (
            record is None
            or not namespace_is_proven(record.context.pid_namespace)
            or not pid_alive(record.pid)
            or not flock_is_held(name, pid_path=path)
        ):
            msg = f"no live, attributable holder of {name} at {path}"
            raise HandoverRefusedError(msg)
        return record.pid

    def standby(self) -> None:
        if current_generation() != self.candidate:
            msg = "standby probe must run inside the candidate image generation"
            raise HandoverRefusedError(msg)
        if WorkerGeneration.objects.state_of(self.candidate) == WorkerGeneration.State.ACTIVE:
            self.active()
            return
        self._holder(worker_successor_lock_path(), WORKER_SUCCESSOR_SINGLETON)
        if WorkerGeneration.objects.state_of(self.candidate) != WorkerGeneration.State.STARTING:
            msg = "candidate is not STARTING while standing by"
            raise HandoverRefusedError(msg)

    def active(self) -> None:
        if WorkerGeneration.objects.state_of(self.candidate) != WorkerGeneration.State.ACTIVE:
            msg = "candidate has not activated"
            raise HandoverRefusedError(msg)
        holders = {
            self._holder(default_pid_path(WORKER_SINGLETON), WORKER_SINGLETON),
            self._holder(worker_control_lock_path(), WORKER_SINGLETON),
        }
        if health_dir := os.environ.get("T3_WORKER_HEALTH_DIR"):
            holders.add(self._holder(Path(health_dir) / "worker.pid", "worker-health"))
        if len(holders) != 1:
            msg = "candidate does not hold every worker lock in one process"
            raise HandoverRefusedError(msg)

    def check_schema(self) -> None:
        baseline = self._record().value.get("migrations")
        if not isinstance(baseline, list):
            msg = "prepared hand-over has no applied-schema baseline; no hand-back is safe"
            raise HandoverRefusedError(msg)
        if advanced := sorted(set(applied_migrations()) - set(baseline)):
            msg = f"no hand-back: applied migrations {', '.join(advanced)}; roll forward"
            raise HandoverRefusedError(msg)

    def quiesce_candidate(self) -> str:
        with transaction.atomic():
            self._record()
            candidate = WorkerGeneration.objects.select_for_update().filter(sha=self.candidate).first()
            if candidate is None:
                msg = "prepared candidate generation is missing"
                raise HandoverRefusedError(msg)
            if candidate.state == WorkerGeneration.State.STARTING:
                candidate.fail(reason="deployment aborted before activation")
            elif candidate.state == WorkerGeneration.State.ACTIVE:
                candidate.begin_drain(deadline=timezone.now() + timedelta(minutes=30))
            elif candidate.state not in {
                WorkerGeneration.State.DRAINING,
                WorkerGeneration.State.FAILED,
                WorkerGeneration.State.RETIRED,
            }:
                msg = f"candidate has unknown generation state {candidate.state!r}"
                raise HandoverRefusedError(msg)
            return candidate.state

    def resume_candidate(self) -> str:
        self._record()
        draining = WorkerGeneration.objects.for_sha(self.candidate).filter(state=WorkerGeneration.State.DRAINING)
        if candidate := draining.first():
            candidate.resume()
        return WorkerGeneration.objects.state_of(self.candidate)

    def abort(self, reason: str) -> None:
        with transaction.atomic():
            self.check_schema()
            self._fail_candidate_and_reinstate(reason)

    def reinstate(self, reason: str) -> None:
        """The whole-stack rollback: no hand-over was prepared, so there is no baseline to check.

        The candidate's boot failed the generation the global drain left ACTIVE (``hand_over`` fails every other active
        one), and a failed generation refuses to boot. Fail the candidate and let the previous one start again.
        """
        with transaction.atomic():
            self._fail_candidate_and_reinstate(reason)

    def _fail_candidate_and_reinstate(self, reason: str) -> None:
        candidate = WorkerGeneration.objects.for_sha(self.candidate).first()
        if candidate is not None and candidate.state not in WorkerGeneration.RESTARTABLE_STATES:
            candidate.fail(reason=reason)
        WorkerGeneration.objects.reinstate(self.current)
