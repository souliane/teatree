"""The worker's own jobs in a run pod: a closed set of typed requests, the program that runs them, and their result.

The worker names a job kind and its arguments, never a program or a script. The run pod starts this module from the
image (``-P``: nothing in the checkout is importable), which runs the kind's fixed steps in the checkout and writes a
typed result into the folder the runner gives a job beside its socket. The worker reads that file as data, bound to
the run it named and, for a job that judges a commit, to that commit; it takes the worse of it and the exit status the
runner reported, so a file never passes a failure. A new kind is one request class here and one entry in ``KINDS``.
"""

import json
import os
import re
import signal
import stat
import subprocess  # noqa: S404 — the job's fixed steps (git hook run, prek), started in the run pod, never the worker
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final, TypedDict

from teatree.agent_sandbox.demand import run_sockets_root
from teatree.agent_sandbox.real_t3 import real_t3
from teatree.agent_sandbox.run_directories import RUN_NAME, new_run_name, run_directory
from teatree.config.control_database import REACH_SETTINGS
from teatree.core.invocation_cwd import INVOCATION_CWD_ENV
from teatree.paths import SourceTree
from teatree.utils.exit_status import SIGNAL_STATUS, exit_status
from teatree.utils.git_containment.argv import GATE_HOOKS
from teatree.utils.git_containment.checkout_content import QualityTool

if TYPE_CHECKING:
    from teatree.agent_sandbox.identity import ChildIdentity
    from teatree.agent_sandbox.placement import CaptureLimits

JOB_TARGET: Final = "job"
JOB_MODULE: Final = "teatree.agent_sandbox.slot_jobs"
RESULT_DIRECTORY: Final = "outcome"
RESULT_NAME: Final = "result.json"
#: Set by the runner for a job's run alone: the file the job writes its result to.
RESULT_SETTING: Final = "FACTORY_AGENT_JOB_RESULT"
RESULT_LIMIT_BYTES: Final = 4096
RESULT_DIRECTORY_MODE: Final = 0o755
# 126/127: a step's program could not start, so it judged nothing.
NEVER_RAN_STATUS: Final = 126
MESSAGE_LIMIT_BYTES: Final = 64 * 1024
#: What git passes a message hook after the message file, for a message given on the command line and for a merge.
MESSAGE_SOURCE: Final = {"commit": "message", "merge": "merge"}
#: The step a job that judges a commit names when the checkout was not at that clean commit before or after its tool.
HEAD_STEP: Final = "head"
#: What would let a tool step reach the control database, or run anything but the image's own teatree in the checkout.
TOOL_UNSET: Final = frozenset({SourceTree.SETTING, "PYTHONPATH", INVOCATION_CWD_ENV, *REACH_SETTINGS})
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}")
_HOOK_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
_REQUEST_KEYS = frozenset({"run", "kind", "arguments"})
_RESULT_KEYS = frozenset({"run", "kind", "state", "step", "status", "head"})


class JobRefusedError(ValueError):
    """The request is not one of the jobs this module runs, so nothing of it ran."""


class UnusableResultError(ValueError):
    """The job's result file is not one a verdict can rest on; the text says why, never what the file held."""


class JobKind(StrEnum):
    GATE_HOOKS = "gate-hooks"
    PRE_PUSH_HOOKS = "pre-push-hooks"
    QUALITY_RUN = "quality-run"

    @property
    def hooks(self) -> bool:
        """A commit's, a merge's or a push's hooks, which always find a job run: other kinds leave them one."""
        return self in {JobKind.GATE_HOOKS, JobKind.PRE_PUSH_HOOKS}


class JobState(StrEnum):
    PASSED = "passed"
    REFUSED = "refused"
    NEVER_RAN = "never-ran"
    STOPPED = "stopped"

    @classmethod
    def of_status(cls, status: int) -> "JobState":
        if status == 0:
            return cls.PASSED
        if status < 0 or status >= SIGNAL_STATUS:
            return cls.STOPPED
        return cls.NEVER_RAN if status >= NEVER_RAN_STATUS else cls.REFUSED

    def admits(self, status: int) -> bool:
        return JobState.of_status(status) is self


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or "\0" in value:
        msg = f"{what} is not text"
        raise JobRefusedError(msg)
    return value


@dataclass(frozen=True, slots=True)
class Step:
    name: str
    argv: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    seconds: int | None = None
    unset: frozenset[str] = frozenset()

    def environment(self) -> dict[str, str] | None:
        if not (self.env or self.unset):
            return None
        return {**{name: value for name, value in os.environ.items() if name not in self.unset}, **self.env}


@dataclass(frozen=True, slots=True)
class GateHooks:
    """A commit's or a merge's gate hooks, as git runs them and in git's order; the message reaches them as a file."""

    verb: str
    message: str = ""
    kind: ClassVar[JobKind] = JobKind.GATE_HOOKS
    judged_head: ClassVar[str] = ""

    def __post_init__(self) -> None:
        if _text(self.verb, "the verb") not in MESSAGE_SOURCE:
            msg = f"{self.verb!r} is not a verb whose gate hooks a job runs"
            raise JobRefusedError(msg)
        if len(_text(self.message, "the message").encode()) > MESSAGE_LIMIT_BYTES:
            msg = f"the message is longer than {MESSAGE_LIMIT_BYTES} bytes"
            raise JobRefusedError(msg)

    @property
    def step_names(self) -> tuple[str, ...]:
        return GATE_HOOKS[self.verb]

    def prepared(self, scratch: Path) -> list[Step]:
        message = scratch / "message"
        message.write_bytes(self._merge_message() if self.verb == "merge" else f"{self.message}\n".encode())
        return [
            Step(hook, ("git", "hook", "run", "--ignore-missing", hook, *self._arguments(hook, message)))
            for hook in self.step_names
        ]

    def _arguments(self, hook: str, message: Path) -> tuple[str, ...]:
        match hook:
            case "prepare-commit-msg":
                return ("--", str(message), MESSAGE_SOURCE[self.verb])
            case "commit-msg":
                return ("--", str(message))
            case _:
                return ()

    @staticmethod
    def _merge_message() -> bytes:
        where = subprocess.run(
            ["git", "rev-parse", "--git-path", "MERGE_MSG"],  # noqa: S607 — the run pod's own git
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(where.stdout.strip()).read_bytes()


@dataclass(frozen=True, slots=True)
class PrePushHooks:
    """The repository's pre-push hooks through prek over the pushed range, with the image's own gates skipped."""

    from_ref: str
    to_ref: str
    skipped: tuple[str, ...] = ()
    kind: ClassVar[JobKind] = JobKind.PRE_PUSH_HOOKS
    step_names: ClassVar[tuple[str, ...]] = ("prek",)
    judged_head: ClassVar[str] = ""

    def __post_init__(self) -> None:
        if not all(_SHA.fullmatch(_text(ref, "a pushed ref")) for ref in (self.from_ref, self.to_ref)):
            msg = "the pushed range is not two object names"
            raise JobRefusedError(msg)
        if not isinstance(self.skipped, list | tuple):
            msg = "the skipped hooks are not a list"
            raise JobRefusedError(msg)
        if not all(_HOOK_ID.fullmatch(_text(hook, "a skipped hook")) for hook in self.skipped):
            msg = "a skipped hook is not a hook id"
            raise JobRefusedError(msg)
        object.__setattr__(self, "skipped", tuple(self.skipped))

    def prepared(self, _scratch: Path) -> list[Step]:
        skips = [word for hook in self.skipped for word in ("--skip", hook)]
        argv = ("prek", "run", "--stage", "pre-push", "--from-ref", self.from_ref, "--to-ref", self.to_ref)
        return [Step("prek", (*argv, *skips))]


@dataclass(frozen=True, slots=True)
class QualityRun:
    """One of the checkout's quality tools through the image's own ``t3``, judging the clean commit the worker named.

    Its words are fixed per tool; only the commit and the base branch are the request's, both checked here.
    """

    tool: str
    head: str
    base: str
    kind: ClassVar[JobKind] = JobKind.QUALITY_RUN

    def __post_init__(self) -> None:
        if _text(self.tool, "the tool") not in set(QualityTool):
            msg = f"{self.tool!r} is not a quality tool a job runs"
            raise JobRefusedError(msg)
        if not _SHA.fullmatch(_text(self.head, "the commit")):
            msg = "the commit is not an object name"
            raise JobRefusedError(msg)
        if not _REF.fullmatch(_text(self.base, "the base")) or ".." in self.base:
            msg = f"{self.base!r} is not a branch or tag name"
            raise JobRefusedError(msg)

    @property
    def judged_head(self) -> str:
        return self.head

    @property
    def step_names(self) -> tuple[str, ...]:
        return (self.tool, HEAD_STEP)

    def prepared(self, _scratch: Path) -> list[Step]:
        return [Step(self.tool, (real_t3(os.environ), *self._words()), unset=TOOL_UNSET)]

    def _words(self) -> tuple[str, ...]:
        head, base = ("--expect-sha", self.head), ("--base", self.base)
        return {
            QualityTool.VERIFY_GATES: ("tool", "verify-gates", *head),
            QualityTool.PUSH_GATE: ("tool", "push-gate", *base, "--run"),
            QualityTool.REVIEW_EVIDENCE: ("tool", "review-evidence", *head, *base),
            QualityTool.REVERT_SWEEP: ("tool", "revert-sweep", *head, *base),
            QualityTool.MUTATION_RUN: ("mutation", "run", "--target", self.base),
            QualityTool.MUTANT_TABLE: ("teatree", "mutant_table", "measure", *head),
        }[QualityTool(self.tool)]


type JobRequest = GateHooks | PrePushHooks | QualityRun
KINDS: Final[Mapping[JobKind, type[GateHooks] | type[PrePushHooks] | type[QualityRun]]] = {
    JobKind.GATE_HOOKS: GateHooks,
    JobKind.PRE_PUSH_HOOKS: PrePushHooks,
    JobKind.QUALITY_RUN: QualityRun,
}


class JobRequests:
    """The one wording of a job request between the worker, which signs it as a run's argument, and the run pod."""

    @staticmethod
    def encode(request: JobRequest, run: str) -> str:
        arguments = {field.name: getattr(request, field.name) for field in fields(request)}
        return json.dumps({"run": run, "kind": request.kind.value, "arguments": arguments}, sort_keys=True)

    @staticmethod
    def decode(text: str) -> tuple[str, JobRequest]:
        try:
            document = json.loads(text)
        except ValueError as exc:
            msg = "the request is not JSON"
            raise JobRefusedError(msg) from exc
        if not (isinstance(document, dict) and document.keys() == _REQUEST_KEYS):
            msg = "the request does not name exactly a run, a kind and its arguments"
            raise JobRefusedError(msg)
        run, kind, arguments = document["run"], document["kind"], document["arguments"]
        if not RUN_NAME.fullmatch(_text(run, "the run")) or kind not in set(JobKind):
            msg = f"the request names no run of this pod or no job kind: {kind!r}"
            raise JobRefusedError(msg)
        request_class = KINDS[JobKind(kind)]
        if not (isinstance(arguments, dict) and arguments.keys() == {field.name for field in fields(request_class)}):
            msg = f"the arguments of a {kind} job are not its own"
            raise JobRefusedError(msg)
        return run, request_class(**arguments)


class ResultRecord(TypedDict):
    run: str
    kind: str
    state: str
    step: str
    status: int
    head: str


@dataclass(frozen=True, slots=True)
class JobResult:
    """What a job's steps came to: its state, the deciding step (none for a pass), its status, the commit it passed."""

    state: JobState
    step: str
    status: int
    head: str = ""

    def record(self, run: str, kind: JobKind) -> ResultRecord:
        return {
            "run": run,
            "kind": kind.value,
            "state": self.state.value,
            "step": self.step,
            "status": self.status,
            "head": self.head,
        }

    @classmethod
    def read(cls, run_folder: Path, run: str, request: JobRequest) -> "JobResult | str":
        """The result the job named *run* left for *request*, or why there is none a verdict can rest on."""
        try:
            return cls._validated(cls._document(run_folder / RESULT_DIRECTORY), run, request)
        except OSError as exc:
            return f"the job left no result that could be read ({type(exc).__name__})"
        except UnusableResultError as exc:
            return str(exc)

    @classmethod
    def _validated(cls, document: Mapping[str, object], run: str, request: JobRequest) -> "JobResult":
        if document["run"] != run or document["kind"] != request.kind.value:
            msg = "the job's result names another run or another kind"
            raise UnusableResultError(msg)
        state, step, status = document["state"], document["step"], document["status"]
        if not (isinstance(state, str) and isinstance(step, str) and type(status) is int):
            msg = "the job's result names no state, step or status of this job"
            raise UnusableResultError(msg)
        if state not in set(JobState) or step not in {"", *request.step_names}:
            msg = "the job's result names no state, step or status of this job"
            raise UnusableResultError(msg)
        if not JobState(state).admits(status):
            msg = f"the job's result says {state} with status {status}"
            raise UnusableResultError(msg)
        if document["head"] != (request.judged_head if state == JobState.PASSED else ""):
            msg = "the job's result names another commit than the one it was asked to judge"
            raise UnusableResultError(msg)
        return cls(JobState(state), step, status, request.judged_head if state == JobState.PASSED else "")

    @staticmethod
    def _document(directory: Path) -> Mapping[str, object]:
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            descriptor = os.open(RESULT_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        finally:
            os.close(folder)
        with os.fdopen(descriptor, "rb") as result:
            raw = result.read(RESULT_LIMIT_BYTES + 1) if stat.S_ISREG(os.fstat(result.fileno()).st_mode) else None
        if raw is None or len(raw) > RESULT_LIMIT_BYTES:
            msg = f"the job's result is not a regular file of at most {RESULT_LIMIT_BYTES} bytes"
            raise UnusableResultError(msg)
        try:
            document = json.loads(raw)
        except ValueError as exc:
            msg = "the job's result is not JSON"
            raise UnusableResultError(msg) from exc
        if not (isinstance(document, dict) and document.keys() == _RESULT_KEYS):
            msg = "the job's result does not hold exactly a run, a kind, a state, a step, a status and a commit"
            raise UnusableResultError(msg)
        return document


@dataclass(frozen=True, slots=True)
class JobRun:
    """A job's run as the worker saw it: the runner's exit status, the output's tail, and the result or its absence."""

    status: int
    output: str
    result: JobResult | str

    @property
    def state(self) -> JobState | None:
        """The worse of the exit status and the result; ``None`` when no verdict can rest on them."""
        if self.status < 0 or self.status >= SIGNAL_STATUS:
            return JobState.STOPPED
        if isinstance(self.result, str):
            return JobState.NEVER_RAN if self.status >= NEVER_RAN_STATUS else None
        return self.result.state if self.result.status == self.status else None

    @property
    def missing(self) -> str:
        if isinstance(self.result, str):
            return self.result
        return f"the job's result says status {self.result.status}, its run ended with {self.status}"


class SlotJobs:
    """The worker's side: a job runs on a seat of the jobs' own pool, so agent runs never hold its place."""

    @staticmethod
    def run(request: JobRequest, *, cwd: Path, limits: "CaptureLimits") -> JobRun:
        from teatree.agent_sandbox.dispatch import SlotSeats

        name = new_run_name()
        command = [JOB_TARGET, JobRequests.encode(request, name)]
        status, output = SlotSeats.capture_job(command, cwd=cwd, limits=limits, run_name=name, hooks=request.kind.hooks)
        return JobRun(status, output, JobResult.read(run_directory(run_sockets_root(os.environ), name), name, request))

    @staticmethod
    def result_folder(slot_dir: Path, identity: "ChildIdentity | None") -> dict[str, str]:
        """The runner's side: a job's run alone gets a folder it may write, beside the socket folder it may not."""
        folder = slot_dir / RESULT_DIRECTORY
        try:
            folder.mkdir(mode=RESULT_DIRECTORY_MODE, exist_ok=True)
            if identity is not None:
                os.chown(folder, identity.uid, identity.gid, follow_symlinks=False)
        except OSError as exc:
            sys.stderr.write(f"the job runs with no result folder, so the worker reads no verdict: {exc}\n")
            return {}
        return {RESULT_SETTING: str(folder / RESULT_NAME)}


class JobProgram:
    """The run pod's side: run the request's steps in the checkout, the first that does not pass deciding the job."""

    @staticmethod
    def main(argv: Sequence[str]) -> int:
        try:
            run, request = JobRequests.decode(argv[0] if len(argv) == 1 else "")
        except JobRefusedError as exc:
            sys.stderr.write(f"the job was not run: {exc}\n")
            return NEVER_RAN_STATUS
        if not (destination := os.environ.get(RESULT_SETTING, "")):
            sys.stderr.write("the job was not run: this run has no folder for its result\n")
            return NEVER_RAN_STATUS
        result = JobProgram.ran(request)
        staged = Path(destination).with_name(f".{RESULT_NAME}.{os.getpid()}")
        try:
            staged.write_text(json.dumps(result.record(run, request.kind)), encoding="utf-8")
            staged.replace(destination)
        except OSError as exc:
            sys.stderr.write(f"the job's result could not be written: {exc}\n")
        return result.status

    @staticmethod
    def ran(request: JobRequest) -> JobResult:
        with tempfile.TemporaryDirectory(prefix="factory-job-") as scratch:
            try:
                steps = request.prepared(Path(scratch))
            except (OSError, subprocess.CalledProcessError) as exc:
                sys.stderr.write(f"the job's steps could not be prepared: {exc}\n")
                return JobResult(JobState.NEVER_RAN, "", NEVER_RAN_STATUS)
            if unbound := JobProgram.unbound(request.judged_head):
                return JobProgram._judged_nothing(unbound)
            for step in steps:
                if (stepped := JobProgram._stepped(step)).state is not JobState.PASSED:
                    return stepped
            if unbound := JobProgram.unbound(request.judged_head):
                return JobProgram._judged_nothing(unbound)
        return JobResult(JobState.PASSED, "", 0, request.judged_head)

    @staticmethod
    def _stepped(step: Step) -> JobResult:
        sys.stdout.flush()
        try:
            done = subprocess.run(  # noqa: S603 — a step of the request's kind, no shell
                step.argv, check=False, env=step.environment(), timeout=step.seconds
            )
        except subprocess.TimeoutExpired:
            sys.stderr.write(f"{step.name} ran past {step.seconds}s and was stopped\n")
            return JobResult(JobState.STOPPED, step.name, exit_status(-signal.SIGKILL))
        except OSError as exc:
            sys.stderr.write(f"{step.name} could not start: {exc}\n")
            return JobResult(JobState.NEVER_RAN, step.name, NEVER_RAN_STATUS)
        status = exit_status(done.returncode)
        return JobResult(JobState.of_status(status), step.name, status)

    @staticmethod
    def unbound(head: str) -> str:
        """Why the checkout is not at the clean commit *head*, or ``""``; a job judging no commit is never unbound."""
        if not head:
            return ""
        try:
            observed = subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD"],  # noqa: S607 — the run pod's own git
                capture_output=True,
                text=True,
                check=False,
            )
            changed = subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=no"],  # noqa: S607 — the run pod's own git
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return f"git could not be started ({exc})"
        if observed.returncode or observed.stdout.strip() != head:
            return f"the checkout is at {observed.stdout.strip() or 'no commit'}, not {head}"
        return "the checkout has uncommitted changes to tracked files" if changed.returncode or changed.stdout else ""

    @staticmethod
    def _judged_nothing(unbound: str) -> JobResult:
        sys.stderr.write(f"the job judged no commit: {unbound}\n")
        return JobResult(JobState.NEVER_RAN, HEAD_STEP, NEVER_RAN_STATUS)


if __name__ == "__main__":
    sys.exit(JobProgram.main(sys.argv[1:]))
