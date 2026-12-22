"""The repository's hooks run in a slot, never in the worker: the one verdict a push and a commit or merge share."""

from dataclasses import dataclass
from pathlib import Path

from teatree.agent_sandbox.placement import (
    TIMED_OUT_STATUS,
    CaptureLimits,
    NoIdleSlotError,
    RunLostError,
    RunRefusedError,
    SeatWaitError,
    SlotLostMidRunError,
)
from teatree.agent_sandbox.slot_jobs import NEVER_RAN_STATUS, JobRequest, JobRun, JobState, SlotJobs
from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.utils.command_redaction import redact_secrets

OUTPUT_TAIL_BYTES = 4000
NO_VERDICT_STATUS = NEVER_RAN_STATUS
# prek 0.4: status 2 plus this line when a hook repository cannot be fetched; a broken config is also status 2.
PREK_ERROR_STATUS = 2
PREK_HOOKS_UNINSTALLED = "Failed to init hooks"
PASSED = PushVerdict(PushFailure.NONE, "")
PUSH_GATES = "the pre-push gates"
ABORT_OPENING = f"{PUSH_GATES} did not reach a verdict ("
PRE_PUSH_HOOKS = "the repository's pre-push hooks"
SEAT_WAIT_REASON = f"every seat stayed held, so {PRE_PUSH_HOOKS} were not started"


class HooksNeverRanError(RuntimeError):
    """The repository's hooks could not start at all: a fault of the box, which no pushed content can cause."""


def tail(text: str) -> str:
    return redact_secrets(text.strip())[-OUTPUT_TAIL_BYTES:]


def refused(gate: str, output: str, *, subject: str = "the push") -> PushVerdict:
    return PushVerdict(PushFailure.GATE_REFUSED, f"{gate} refused {subject}:\n{tail(output)}")


def aborted(reason: str, *, gates: str = PUSH_GATES) -> PushVerdict:
    return PushVerdict(
        PushFailure.GATE_ABORTED,
        f"{gates} did not reach a verdict ({reason}); this is an infrastructure failure, not a finding "
        "against the branch. Nothing was verified and nothing was rejected.",
    )


def waited_for_a_seat(detail: str) -> bool:
    """The abort this module opens with the seat wait's words; hook output never comes before them."""
    return detail.startswith(f"{ABORT_OPENING}{SEAT_WAIT_REASON}")


@dataclass(frozen=True, slots=True)
class SlotHooks:
    """Which of the repository's hooks a job runs, what they judge, the program that runs them, and their time."""

    what: str
    subject: str
    gates: str
    runner: str
    limits: CaptureLimits

    def _aborted(self, reason: str) -> PushVerdict:
        return aborted(reason, gates=self.gates)

    def verdict(self, repo: str, request: JobRequest) -> PushVerdict:
        """PASSED, a refusal with the hooks' output, or an abort; raises :class:`HooksNeverRanError` if none started."""
        return self.ran(repo, request)[0]

    def ran(self, repo: str, request: JobRequest) -> tuple[PushVerdict, str]:
        """:meth:`verdict` and the output's tail the job left, for a caller that reports a pass too."""
        try:
            run = SlotJobs.run(request, cwd=Path(repo), limits=self.limits)
        except SeatWaitError as exc:
            return self._aborted(f"every seat stayed held, so {self.what} were not started: {exc}"), ""
        except (SlotLostMidRunError, RunLostError) as exc:
            return self._aborted(f"{self.what} were running when the run was lost: {exc}"), ""
        except (NoIdleSlotError, RunRefusedError) as exc:
            raise HooksNeverRanError(str(exc)) from exc
        if run.status == TIMED_OUT_STATUS:
            stopped = f"{self.what} ran past {self.limits.run_seconds:g}s and were stopped"
            return self._aborted(stopped), tail(run.output)
        ended = f"{self.runner} in the slot ended with status {run.status}: {tail(run.output) or 'no output'}"
        if run.state is JobState.NEVER_RAN:
            raise HooksNeverRanError(ended)
        return self._judged(run, ended), tail(run.output)

    def _judged(self, run: JobRun, ended: str) -> PushVerdict:
        """The verdict the worse of the job's exit status and its result allows: a pass needs both to say so."""
        match run.state:
            case JobState.PASSED:
                return PASSED
            case JobState.REFUSED if not (run.status == PREK_ERROR_STATUS and PREK_HOOKS_UNINSTALLED in run.output):
                return refused(self.what, run.output, subject=self.subject)
            case None:
                return self._aborted(f"{run.missing}; {ended}")
            case _:
                return self._aborted(ended)
