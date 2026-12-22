"""``manage.py worker`` — run the singleton loop-timer worker.

Acquires the ``worker`` flock singleton and a second flock beside the control
database (:func:`teatree.utils.singleton.singleton`) so at most one worker
drains each control database, installs SIGTERM/SIGINT
handlers that ask the supervisor to shut down (SIGTERM parks the runs in progress first, SIGINT stops at once),
then runs the executor pool
(:class:`teatree.loops.worker.LoopWorker`). A second invocation while a worker is
alive refuses immediately with a non-zero exit (the ``flock`` is the lock; the pid
in the file is diagnostic only).

Every refusal is recorded against its REASON. The supervisor restarts a
refused worker indefinitely, so a race this deployment can never win — a singleton
held from outside the container, over a lock file the two share through a bind mount —
otherwise looks exactly like an ordinary restart cycle while the deployed worker never
runs at all. :data:`~teatree.utils.singleton_refusals.ESCALATION_THRESHOLD` identical
refusals in a row are reported as the failure they are, and ``t3 doctor check`` fails
on the standing streak until an acquire succeeds.
"""

import os
import signal
import time
from types import FrameType
from typing import Protocol

from django.db import DatabaseError
from django_typer.management import TyperCommand

from teatree.config.control_database import control_db_url
from teatree.core.mode_resolution import PresetBeyondCeilingError
from teatree.core.modelkit.db_retry import is_missing_table_error
from teatree.core.models import WorkerGeneration
from teatree.core.runtime_host import require_kubernetes
from teatree.generation import WORKER_GENERATION_TABLE, current_generation, short_sha
from teatree.utils.singleton import AlreadyRunningError, PytestHomeGuard

#: Exit code for a worker refused the same way N times running — distinct from the 1 an
#: ordinary (possibly transient) refusal exits with, so a supervisor or a `docker inspect`
#: can tell a starved worker from a lost deploy hand-over.
STARVED_EXIT = 5

#: Seconds a successor worker stands by for the locks its predecessor holds; unset starts a plain worker.
STANDBY_ENV = "FACTORY_WORKER_STANDBY_SECONDS"


class WorkerProcess(Protocol):
    def run(self) -> None: ...

    def request_stop(self) -> None: ...

    def request_checkpoint_stop(self) -> None: ...


class Command(TyperCommand):
    help = "Run the singleton loop-timer worker — K pinned executors, no OS scheduler."

    def handle(self) -> None:
        from teatree.utils.singleton import WORKER_SINGLETON, worker_locks

        require_kubernetes()
        PytestHomeGuard.refuse_external_database(control_db_url(os.environ))
        from teatree.utils.singleton_refusals import clear_refusals

        standby_seconds = float(os.environ.get(STANDBY_ENV) or 0)
        self._stopping = False
        self._yielding = False
        self._resuming = False
        self._worker: WorkerProcess | None = None
        signal.signal(signal.SIGTERM, self._shutdown)
        signal.signal(signal.SIGINT, self._shutdown)
        signal.signal(signal.SIGUSR1, self._yield_locks)
        signal.signal(signal.SIGUSR2, self._resume_locks)
        try:
            while not self._stopping:
                with worker_locks(standby_seconds=standby_seconds):
                    clear_refusals(WORKER_SINGLETON)
                    if generation := current_generation():
                        self._boot_generation(generation)
                    self._worker = self.create_worker()
                    self._worker.run()
                    self._worker = None
                if not self._yielding or self._stopping:
                    return
                self.stdout.write("worker: yielded all worker locks; waiting for hand-back or retirement")
                self.stdout.flush()
                while not self._resuming and not self._stopping:
                    time.sleep(0.05)
                self._yielding = False
                self._resuming = False
                standby_seconds = max(standby_seconds, 60.0)
        except AlreadyRunningError as exc:
            raise SystemExit(self._report_refusal(exc)) from exc
        except PresetBeyondCeilingError as exc:
            self.stderr.write(f"worker not started: {exc}")
            raise SystemExit(1) from exc

    def create_worker(self) -> WorkerProcess:
        from teatree.loops.worker import LoopWorker

        return LoopWorker()

    def _shutdown(self, signum: int, _frame: FrameType | None) -> None:
        first_stop_signal = not self._stopping and signum == signal.SIGTERM
        self._stopping = True
        if self._worker is None:
            raise SystemExit(0)
        if first_stop_signal:
            self._worker.request_checkpoint_stop()
        else:
            self._worker.request_stop()

    def _yield_locks(self, _signum: int, _frame: FrameType | None) -> None:
        self._yielding = True
        if self._worker is not None:
            self._worker.request_checkpoint_stop()

    def _resume_locks(self, _signum: int, _frame: FrameType | None) -> None:
        self._resuming = True

    def _boot_generation(self, generation: str) -> None:
        """Boot this generation: failed or retired exits non-zero, an unmigrated registry reads as unregistered.

        Holding every worker lock proves the generation it replaces is gone, so its claims are released at once.
        """
        try:
            row = WorkerGeneration.objects.hand_over(generation)
        except DatabaseError as exc:
            if not is_missing_table_error(exc, table=WORKER_GENERATION_TABLE):
                raise
            self.stderr.write(f"worker generation {short_sha(generation)} is unregistered")
            return
        if row.state in WorkerGeneration.RESTARTABLE_STATES:
            self.stderr.write(f"worker generation {short_sha(generation)} is {row.state}")
            raise SystemExit(1)

    def _report_refusal(self, exc: AlreadyRunningError) -> int:
        """Record the refusal against its reason and return the exit code it earns."""
        from teatree.utils.singleton_refusals import record_refusal

        streak = record_refusal(exc.name, fingerprint=exc.reason_fingerprint)
        self.stderr.write(str(exc))
        if not streak.escalated:
            return 1
        self.stderr.write(
            f"FATAL this worker has now been refused {streak.count} times running for the SAME reason — "
            "restarting cannot resolve it, and every refused boot re-runs the full provisioning pass first. "
            "Stop the holder named above (`t3 worker stop`, or end the process outside this runtime) so the "
            "deployed worker can start. `t3 doctor check` fails on this until an acquire succeeds."
        )
        return STARVED_EXIT
