"""A stranded branch's push: queued by the tick, run by the worker, its outcome kept on the queue row."""

import datetime as dt
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import NotRequired, TypedDict
from uuid import uuid4

from django.tasks import TaskResultStatus, task
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agent_sandbox.push_gates import GATES_BUDGET_SECONDS
from teatree.agent_sandbox.slot_hooks import waited_for_a_seat
from teatree.config.branch_namespace import branch_prefix
from teatree.core.forge_push import PUSH_TIMEOUT_SECONDS, VERIFY_TIMEOUT_SECONDS, PushOutcome, push_branch
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.forge_push_verdict import PushFailure
from teatree.core.modelkit.advisory_lock import advisory_session_claim, advisory_session_held
from teatree.core.modelkit.db_retry import wait_out_locked_writes
from teatree.core.models import LoopLease, PullRequest, TaskAttempt, Ticket, Worktree
from teatree.core.models.worktree_occupancy import occupancy_holder
from teatree.core.review.mr_text_refresh import open_pr_url, refresh_after_push
from teatree.core.review.pushed_head_look import look_at_pushed_head
from teatree.core.task_parts.branches import is_part_branch
from teatree.forge_writer.rules.push import NOTE_PREFIX
from teatree.started_tickets import (
    banned_line_rewrite,
    branch_replacement,
    held_phase,
    merged_branch,
    phases,
    push_asks,
    push_seam,
    stranded,
)
from teatree.started_tickets.factory_branch import OpenRequestUnknownError, checkout_row, factory_branch_of
from teatree.started_tickets.open_request_review import REVIEW_FIRST
from teatree.started_tickets.window import failure_text
from teatree.utils import git_run
from teatree.utils.git_containment import gated_write
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)

RESERVATION_SECONDS = int(GATES_BUDGET_SECONDS + PUSH_TIMEOUT_SECONDS + VERIFY_TIMEOUT_SECONDS) + 300
RETRY_COOLDOWN = dt.timedelta(minutes=30)
APPLIED_KEY = "factory_stranded_push_applied"


class Request(TypedDict):
    path: str
    branch: str
    sha: str
    holder: NotRequired[str]
    kept_for: NotRequired[int]
    replaces: NotRequired[str]


class Push(Request):
    landed: bool
    pushed_sha: str
    detail: str
    notes: str
    #: Set when the checks were not started because every seat stayed held: the push says nothing about the work.
    seat_wait: NotRequired[bool]
    #: Set when the checks refused the commits themselves, which only a repair of the work lifts.
    checks_refused: NotRequired[bool]
    review_wait: NotRequired[bool]


class Recorded(TypedDict):
    pushes: list[Push]


def mark_acted_on(ticket: Ticket, job_id: str) -> None:
    ticket.merge_extra(merge_into_dicts={APPLIED_KEY: {"job": job_id}})


def acted_on(ticket: Ticket) -> str:
    return str(((ticket.extra or {}).get(APPLIED_KEY) or {}).get("job", ""))


def reservation_name(ticket_id: int) -> str:
    return f"stranded-push:{ticket_id}"


def _moved(request: Request) -> str:
    if is_part_branch(request["branch"]):
        return "a part branch is never pushed: only the ticket's own branch is"
    tip = local_tip(repo=request["path"], ref=BranchRef(request["branch"]).qualified)
    if tip != request["sha"]:
        return f"the branch moved since its tip was read ({request['sha'][:8]} -> {tip[:8] or 'gone'})"
    head = BranchRef.resolve(repo=request["path"], branch="HEAD").name
    if "kept_for" not in request and head != request["branch"]:
        return f"the checkout left the ticket's branch for {head or 'a detached HEAD'} since its tip was read"
    return ""


def _guard_notes(output: str) -> str:
    return " | ".join(line.removeprefix(NOTE_PREFIX) for line in output.splitlines() if line.startswith(NOTE_PREFIX))


def _recorded(
    request: Request, *, pushed_sha: str = "", detail: str = "", notes: str = "", seat_wait: bool = False
) -> Push:
    push = Push(**request, landed=bool(pushed_sha) and not detail, pushed_sha=pushed_sha, detail=detail, notes=notes)
    if seat_wait:
        push["seat_wait"] = True
    return push


def _would_bring_back_a_dropped_commit(path: str, branch: str) -> bool:
    """Whether merging the fetched remote branch brings back a commit this branch once held and no longer does.

    A branch with no reflog cannot tell, and answers as if it would: a merge is only made on proof it is safe.
    """
    ref = BranchRef(branch).qualified
    held_once = git_run.run_strict(repo=path, args=["reflog", "show", "--format=%H", ref]).split()
    if not held_once:
        return True
    dropped = git_run.run_strict(repo=path, args=["rev-list", *held_once, "--not", ref]).split()
    brought = git_run.run_strict(repo=path, args=["rev-list", _fetched(branch), "--not", ref]).split()
    return bool(set(dropped) & set(brought))


def _fetched(branch: str) -> str:
    return f"refs/remotes/origin/{branch}"


def _merged_the_moved_remote(request: Request, outcome: PushOutcome) -> str:
    """The tip after merging what the remote branch gained, or ``""`` when that merge is not made or conflicts.

    A branch rewritten since the remote saw it is not merged with it: the merge would put back the commits the rewrite
    took out, and the non-fast-forward refusal stands.
    """
    if outcome.retry_fetch is None:
        return ""
    path, branch = request["path"], request["branch"]
    if (fetched := outcome.retry_fetch(BranchRef(branch).qualified, _fetched(branch))).returncode:
        logger.warning("The moved remote of %s could not be fetched into %s: %s", branch, path, fetched.stderr.strip())
        return ""
    try:
        if _would_bring_back_a_dropped_commit(path, branch):
            logger.warning("The moved remote of %s would bring back commits %s dropped; not merged", branch, path)
            return ""
        merged = gated_write.merge(path, ["--no-edit", _fetched(branch)])
    except CommandFailedError:
        logger.warning("The moved remote of %s could not be merged into %s", branch, path, exc_info=True)
        git_run.run(repo=path, args=["merge", "--abort"])
        return ""
    if merged.returncode:
        logger.warning("The moved remote of %s could not be merged into %s: %s", branch, path, merged.stderr.strip())
        git_run.run(repo=path, args=["merge", "--abort"])
        return ""
    return local_tip(repo=path, ref=BranchRef(branch).qualified)


def _under_a_factory_name(request: Request) -> Request:
    """A checkout's earlier branch name is pushed only while it carries its ticket's open request, else renamed."""
    if "kept_for" in request or request["branch"].startswith(branch_prefix()) or is_part_branch(request["branch"]):
        return request
    row = checkout_row(request["path"], request["branch"])
    renamed = factory_branch_of(row) if row is not None else ""
    return Request(**{**request, "branch": renamed}) if renamed else request


def _pushed(request: Request, *, ticket: Ticket, own_branch: bool, settle: Callable[[PushOutcome], Push]) -> Push:
    """What *settle* makes of the push's outcome; a push that raised is recorded as refused."""
    try:
        outcome = push_branch(
            repo=request["path"],
            branch=BranchRef(request["branch"]).pinned(request["sha"]),
            replaces=request.get("replaces", ""),
            ship_opens_pr=own_branch,
            gates_waived=own_branch and push_asks.gates_waived(ticket, branch=request["branch"], sha=request["sha"]),
        )
    except Exception as exc:
        logger.exception("Pushing %s of %s raised", request["branch"], request["path"])
        return _recorded(request, detail=f"the push raised {failure_text(exc)}")
    return settle(outcome)


def _replaced(request: Request, *, ticket: Ticket) -> Push:
    """One leased push over the pushed copy the request names; the owner's yes is used only once it landed."""
    branch, replaces = request["branch"], request["replaces"]
    if refusal := branch_replacement.refusal(ticket, path=request["path"], branch=branch, replaces=replaces):
        return _recorded(request, detail=refusal)
    pushed = _pushed(request, ticket=ticket, own_branch=True, settle=partial(_settled, request, ticket=ticket))
    if pushed["landed"]:
        branch_replacement.record(ticket, branch=branch, replaces=replaces)
    return pushed


def _merged_away(request: Request, *, ticket: Ticket) -> str:
    return (
        ""
        if "kept_for" in request
        else merged_branch.merged_away(ticket, path=request["path"], branch=request["branch"])
    )


def _push(request: Request, *, ticket: Ticket, retried: bool = False) -> Push:
    try:
        request = _under_a_factory_name(request)
    except OpenRequestUnknownError as unknown:
        return _recorded(request, detail=str(unknown))
    if refusal := _moved(request) or _merged_away(request, ticket=ticket):
        return _recorded(request, detail=refusal)
    if "replaces" in request:
        return _replaced(request, ticket=ticket)
    own_branch = "kept_for" not in request
    if own_branch and (rewritten := _without_banned_lines(request, ticket=ticket)) is not None:
        return _pushed(rewritten, ticket=ticket, own_branch=True, settle=partial(_settled, rewritten, ticket=ticket))
    settle = partial(_settled_or_merged, request, ticket=ticket, own_branch=own_branch, retried=retried)
    return _pushed(request, ticket=ticket, own_branch=own_branch, settle=settle)


def _without_banned_lines(request: Request, *, ticket: Ticket) -> Request | None:
    """The request once the factory removed the banned lines of its own branch; ``None`` when it rewrote nothing."""
    rewrite = banned_line_rewrite.rewritten(ticket, path=request["path"], name=request["branch"])
    if rewrite.refusal:
        logger.warning("The banned lines of %s were not removed: %s", request["branch"], rewrite.refusal)
    if not rewrite.sha:
        return None
    lease = {"replaces": rewrite.replaces} if rewrite.replaces else {}
    return Request(**{**request, "sha": rewrite.sha, **lease})


def _settled_or_merged(
    request: Request, outcome: PushOutcome, *, ticket: Ticket, own_branch: bool, retried: bool
) -> Push:
    moved_remote = outcome.failure is PushFailure.NON_FAST_FORWARD and own_branch
    if moved_remote and branch_replacement.pending(ticket, path=request["path"], branch=request["branch"]):
        return _recorded(request, detail=f"the owner approved replacing the pushed copy: {branch_replacement.REQUEST}")
    if moved_remote and not retried and (tip := _merged_the_moved_remote(request, outcome)):
        return _push(Request(**{**request, "sha": tip}), ticket=ticket, retried=True)
    return _settled(request, outcome, ticket=ticket, own_branch=own_branch)


def _settled(request: Request, outcome: PushOutcome, *, ticket: Ticket, own_branch: bool = True) -> Push:
    # after a seat wait nothing was checked and nothing stopped: the push is tried again, with no count and no card
    seat_wait = outcome.failure is PushFailure.GATE_ABORTED and waited_for_a_seat(outcome.detail)
    if outcome.failure is PushFailure.GATE_ABORTED and own_branch and not seat_wait:
        push_asks.record_gate_abort(ticket, branch=request["branch"], sha=request["sha"], detail=outcome.detail)
    if not outcome.ok:
        refused = _recorded(request, detail=f"{outcome.failure}: {outcome.detail}", seat_wait=seat_wait)
        if outcome.failure is PushFailure.GATE_REFUSED and not outcome.detail.startswith(push_seam.WAITS):
            refused["checks_refused"] = True
        if outcome.failure is PushFailure.GATE_REFUSED and outcome.detail == REVIEW_FIRST:
            refused["review_wait"] = True
        return refused
    if outcome.pushed_sha != (outcome.opening_merge or request["sha"]):
        return _recorded(
            request, detail=f"the remote holds {outcome.pushed_sha[:8]}, not the queued {request['sha'][:8]}"
        )
    if own_branch:
        push_asks.clear_gate_aborts(ticket, branch=request["branch"])
        refresh_after_push.enqueue(ticket.pk, request["path"], request["branch"])
        _look_at_landed_push(ticket, request["path"], request["branch"], outcome.pushed_sha)
    notes = " | ".join(filter(None, (_guard_notes(outcome.detail), outcome.push_only_hold)))
    return _recorded(request, pushed_sha=outcome.pushed_sha, notes=notes)


def _look_at_landed_push(ticket: Ticket, path: str, branch: str, head: str) -> None:
    """The push landed: the open MR it moved gets its review; a failure is logged, never fails the push."""
    try:
        pr_url = open_pr_url(ticket, path, branch)
        if pr_url and PullRequest.objects.live().filter(ticket=ticket, url=pr_url).exists():
            logger.info("%s", look_at_pushed_head(ticket, pr_url, head))
    except Exception:
        logger.exception("Could not arm the review of the head pushed onto the open MR of %s", branch)


def _last_line(traceback: str) -> str:
    lines = traceback.strip().splitlines()
    return lines[-1] if lines else "no traceback recorded"


def _under_reservation(
    ticket_id: int, requests: list[Request], push: Callable[[Request], Push], *, owner: str
) -> Recorded:
    name = reservation_name(ticket_id)
    # The server gave us the session claim. Only the previous worker's durable lease can still be here.
    if owner and (previous := LoopLease.objects.filter(name=name).values_list("owner", flat=True).first()):
        LoopLease.objects.release(name, owner=previous)
    pushes: list[Push] = []
    for index, request in enumerate(requests):
        if not owner or not LoopLease.objects.acquire(name, owner=owner, lease_seconds=RESERVATION_SECONDS):
            lost = f"the reservation of ticket {ticket_id} is held by another run"
            pushes.extend(_recorded(unsent, detail=lost) for unsent in requests[index:])
            break
        pushes.append(push(request))
    return Recorded(pushes=pushes)


@wait_out_locked_writes()
def _published(ticket_id: int, requests: list[Request], push: Callable[[Request], Push]) -> Recorded:
    name = reservation_name(ticket_id)
    with advisory_session_claim(name) as claimed:
        owner = uuid4().hex if claimed else ""
        try:
            recorded = _under_reservation(ticket_id, requests, push, owner=owner)
            if claimed:
                _release_held_phase(ticket_id, requests, recorded)
            return recorded
        finally:
            # Anchor the queue handoff at the end of even a long push. Release preserves last_acquired_at.
            if claimed and LoopLease.objects.acquire(name, owner=owner, lease_seconds=RESERVATION_SECONDS):
                LoopLease.objects.release(name, owner=owner)


def push_now(ticket_id: int, requests: list[Request]) -> Recorded:
    """Push every request under one reservation, renewed before each push; the return value is the outcome."""
    ticket = Ticket.objects.get(pk=ticket_id)
    return _published(ticket_id, requests, lambda request: _push(request, ticket=ticket))


@task()
def push_stranded_branches(ticket_id: int, requests: list[Request]) -> Recorded:
    return push_now(ticket_id, requests)


def queue(ticket_id: int, requests: Iterable[Request]) -> str:
    return str(push_stranded_branches.enqueue(ticket_id, list(requests)).id)


def _held_again(ticket_id: int, path: str, holder: str) -> bool:
    """Whether a run other than *holder*, the one that queued this push, holds the checkout."""
    rows = Worktree.objects.filter(ticket_id=ticket_id).exclude(occupied_by="").exclude(occupied_by=holder)
    return any(row.worktree_path == path and occupancy_holder(row) is not None for row in rows)


def _push_kept(request: Request, ticket: Ticket) -> Push:
    """A rescue ref names its own commit, so it lands whoever holds the checkout; the attempt records the landing."""
    pushed = _push(request, ticket=ticket)
    if pushed["landed"]:
        ref = BranchRef(request["branch"]).qualified
        TaskAttempt.objects.record_kept_work(request["kept_for"], ref, pushed_sha=pushed["pushed_sha"])
        git_run.run(repo=request["path"], args=["update-ref", "-d", ref, request["sha"]])
    return pushed


def _push_unpushed(ticket_id: int, request: Request) -> Push:
    ticket = Ticket.objects.get(pk=ticket_id)
    if "kept_for" in request:
        return _push_kept(request, ticket)
    if _held_again(ticket_id, request["path"], request.get("holder", "")):
        return _recorded(request, detail="a run holds the checkout again; nothing is pushed under a live run")
    reading = stranded.Checkout(Path(request["path"]), request["branch"]).reading()
    if isinstance(reading, stranded.Unreadable):
        return _recorded(request, detail=f"the remote could not be read: {reading.failure}")
    if reading is None:
        return _recorded(request, detail="no commit of the branch is missing from the remote")
    return _push(request, ticket=ticket)


def _release_held_phase(ticket_id: int, requests: list[Request], recorded: Recorded) -> None:
    pushed = [
        stranded.Checkout(Path(request["path"]), request["branch"]) for request in requests if "kept_for" not in request
    ]
    waiting = {push["path"] for push in recorded["pushes"] if push.get("review_wait")}
    held_phase.release_held_phase(Ticket.objects.get(pk=ticket_id), pushed, awaiting_review=waiting)


@task()
def push_interrupted_work(ticket_id: int, requests: list[Request]) -> Recorded:
    """Push what a run committed and no remote holds, under the stranded push's reservation; then free its phase."""
    return _published(ticket_id, requests, lambda request: _push_unpushed(ticket_id, request))


def queue_interrupted(ticket_id: int, requests: Iterable[Request]) -> str:
    return str(push_interrupted_work.enqueue(ticket_id, list(requests)).id)


def push_in_flight(ticket_id: int) -> "PushJob | None":
    """A push job of *ticket_id*, either kind, still queued or running: both take the same reservation."""
    paths = (push_stranded_branches.module_path, push_interrupted_work.module_path)
    jobs = (PushJob.latest(ticket_id, task_path=path) for path in paths)
    return next((job for job in jobs if job is not None and job.outstanding), None)


@dataclass(frozen=True, slots=True)
class PushJob:
    """The newest push job of a ticket, read back from the queue."""

    id: str
    ticket_id: int
    status: str
    started_at: dt.datetime | None
    finished_at: dt.datetime | None
    pushes: tuple[Push, ...]
    crash: str

    @classmethod
    def latest(cls, ticket_id: int, *, task_path: str = "") -> "PushJob | None":
        """The newest stranded push of the ticket, or of the push job *task_path* names."""
        row = (
            DBTaskResult.objects.filter(
                task_path=task_path or push_stranded_branches.module_path, args_kwargs__args__0=ticket_id
            )
            .order_by("-enqueued_at")
            .first()
        )
        if row is None:
            return None
        recorded = row.return_value or {}
        crash = ""
        if row.status == TaskResultStatus.FAILED:
            crash = f"the push job failed: {row.exception_class_path}: {_last_line(row.traceback)}"
        elif row.status == TaskResultStatus.SUCCESSFUL and not recorded.get("pushes"):
            crash = "the push job left no record"
        return cls(
            str(row.id),
            ticket_id,
            row.status,
            row.started_at,
            row.finished_at,
            tuple(recorded.get("pushes", ())),
            crash,
        )

    @property
    def finished(self) -> bool:
        return self.status in {TaskResultStatus.SUCCESSFUL, TaskResultStatus.FAILED}

    def owes_outcome(self, ticket: Ticket) -> bool:
        """A refusal needs recovery. A landed push can reopen only the review it finished in."""
        if not self.finished or acted_on(ticket) == self.id:
            return False
        if not self.landed:
            return True
        return (
            ticket.state in phases.IN_REVIEW
            and self.finished_at is not None
            and not ticket.transitions.state_edges().filter(created_at__gt=self.finished_at).exists()
        )

    @property
    def outstanding(self) -> bool:
        """A missing session with a live lease means death. A clean release can still be recording its verdict."""
        if self.status != TaskResultStatus.RUNNING:
            return self.status == TaskResultStatus.READY
        name = reservation_name(self.ticket_id)
        if advisory_session_held(name):
            return True
        if self.started_at is None:
            return False
        # The worker may have acquired its lease since the first read.
        return LoopLease.objects.handoff_pending(name, started_at=self.started_at) or advisory_session_held(name)

    @property
    def landed(self) -> bool:
        return self.finished and not self.crash and all(push["landed"] for push in self.pushes)

    @property
    def only_waited_for_a_seat(self) -> bool:
        """Every push that did not land only waited for a seat, so the job says nothing about the work."""
        unlanded = [push for push in self.pushes if not push["landed"]]
        return not self.crash and bool(unlanded) and all(push.get("seat_wait", False) for push in unlanded)

    @property
    def refused_by_the_checks(self) -> bool:
        """Every push that did not land was refused by the checks over its commits, so a re-push alone cannot land."""
        unlanded = [push for push in self.pushes if not push["landed"]]
        return not self.crash and bool(unlanded) and all(push.get("checks_refused", False) for push in unlanded)

    def checks_refusal(self, branch: str, sha: str) -> str:
        """Why the checks refused this job's push of *branch* at *sha*, which pushing that commit again cannot lift."""
        refused = (push for push in self.pushes if self.finished and push.get("checks_refused"))
        return next((push["detail"] for push in refused if (push["branch"], push["sha"]) == (branch, sha)), "")

    @property
    def notes(self) -> str:
        """What the push vetting recorded on the way, a retried dry run included."""
        return " | ".join(note for push in self.pushes if (note := push.get("notes", "")))

    @property
    def refusal(self) -> str:
        return self.crash or "; ".join(
            f"{push['branch']}: {push['detail']}" for push in self.pushes if not push["landed"]
        )

    def cooling(self, shas: set[str]) -> bool:
        """A refused push is not tried again for the same tips until the cooldown has passed."""
        return (
            self.finished
            and not self.landed
            and self.finished_at is not None
            and timezone.now() - self.finished_at < RETRY_COOLDOWN
            and (not self.pushes or shas <= {push["sha"] for push in self.pushes})
        )
