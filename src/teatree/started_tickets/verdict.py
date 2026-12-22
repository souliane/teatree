"""One reading of a started ticket — working, waiting with a reason, or owed an action — that every consumer shares."""

import datetime as dt
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import starmap

from django.db.models import Q
from django.utils import timezone

from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.models.task_cancel_source import settled_by_its_cancel
from teatree.core.models.task_operator_pause import is_operator_paused
from teatree.core.models.ticket_external_review import live_tickets, reviewer_candidates
from teatree.core.repair_loop import RepairHalt, StallFacts
from teatree.loop.question_subjects import SubjectIndex
from teatree.loop.transient_requeue import rewrite_owed
from teatree.started_tickets import (
    asks,
    ended_wait,
    halts,
    infrastructure,
    investigation,
    owed_read,
    phases,
    push_job,
    recovery,
    shipping_hold,
    stranded,
    waits,
)
from teatree.started_tickets.blocker import Blocker
from teatree.started_tickets.push_job import PushJob
from teatree.started_tickets.stranded import MergedAtHead, Unpushed, Unreadable
from teatree.started_tickets.waits import Wait
from teatree.started_tickets.window import failure_text

logger = logging.getLogger(__name__)

IDLE_GRACE = dt.timedelta(hours=2)
ANCHOR_KEY = "factory_started_ticket_anchor"

AUTHOR_STARTED = (*phases.STATE_PHASE, Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED)
POST_MERGE = (Ticket.State.MERGED, Ticket.State.RETRO_RECORDED)


class Kind(StrEnum):
    BUSY = "busy"
    WAITING = "waiting"
    HALTED = "halted"
    CANCELLED = "cancelled"
    IDLE = "idle"
    STRANDED = "stranded"
    UNREADABLE = "unreadable"
    POST_MERGE = "post_merge"

    @property
    def unexplained(self) -> bool:
        """No task and no recorded reason: the sweep owes this ticket an action."""
        return self in {Kind.HALTED, Kind.CANCELLED, Kind.IDLE, Kind.STRANDED, Kind.UNREADABLE}


@dataclass(frozen=True, slots=True)
class Anchor:
    """Where the current halt episode starts: attempts before it no longer spend the repair budget.

    Only an admin's answer moves it (``ladder.apply_answer``); no automatic step restarts the count.
    """

    phase: str
    at: dt.datetime
    via: str

    @classmethod
    def read(cls, ticket: Ticket) -> "Anchor | None":
        raw = (ticket.extra or {}).get(ANCHOR_KEY)
        if not isinstance(raw, dict):
            return None
        try:
            return cls(phase=str(raw["phase"]), at=dt.datetime.fromisoformat(str(raw["at"])), via=str(raw["via"]))
        except (KeyError, ValueError):
            return None

    @classmethod
    def write(cls, ticket: Ticket, *, phase: str, via: str) -> None:
        if not via.startswith("answer:"):
            msg = f"{via!r} would restart ticket {ticket.pk}'s attempt count without an admin's answer"
            raise ValueError(msg)
        ticket.merge_extra(set_keys={ANCHOR_KEY: {"phase": phase, "at": timezone.now().isoformat(), "via": via}})


@dataclass(frozen=True, slots=True)
class Verdict:
    ticket: Ticket
    kind: Kind
    reason: str
    phase: str = ""
    idle_since: dt.datetime | None = None
    due: bool = False
    anchor_pk: int = 0
    on_person: bool = False
    checkouts: tuple[Unpushed, ...] = ()
    unreadable: tuple[Unreadable, ...] = ()
    merged: tuple[MergedAtHead, ...] = ()
    push: PushJob | None = None
    operational_source: str = ""
    settles_on_evidence: bool = False
    renewed: bool = False
    wait_ended: bool = False
    stall: StallFacts | None = None

    @property
    def notice(self) -> str:
        return RepairHalt(self.reason, self.stall).notice

    @property
    def actionable(self) -> bool:
        return self.kind in {Kind.HALTED, Kind.CANCELLED, Kind.STRANDED, Kind.UNREADABLE} or (
            self.settles_on_evidence or (self.kind is Kind.IDLE and self.due)
        )

    def unexplained(self, now: dt.datetime) -> bool:
        """Owed an action, or a decision on the evidence that stays undecided past the idle grace."""
        if self.kind.unexplained or self.renewed:
            return True
        return self.settles_on_evidence and (self.idle_since is None or now - self.idle_since >= IDLE_GRACE)

    @property
    def drift(self) -> str:
        return "; ".join(u.drift for u in self.checkouts if u.drift)

    @property
    def publishes(self) -> bool:
        """The drain queues a push or applies a landed one; a refusal, drift or unreadable remote goes to recovery."""
        if self.kind is not Kind.STRANDED:
            return False
        if self.merged:
            return True
        return self.push.landed if self.push is not None else not self.drift


@dataclass(frozen=True, slots=True)
class Unclassifiable:
    ticket: Ticket
    reason: str

    @classmethod
    def of(cls, ticket: Ticket, exc: Exception) -> "Unclassifiable":
        return cls(ticket, failure_text(exc))


@dataclass(slots=True)
class Context:
    """The per-sweep reads every ticket is classified against."""

    now: dt.datetime
    pending_asks: dict[int, asks.Ask] = field(default_factory=dict)
    owner_questions: dict[int, int] = field(default_factory=dict)
    core_halts: dict[int, DeferredQuestion] = field(default_factory=dict)
    drainable: dict[int, list[stranded.Checkout]] = field(default_factory=dict)
    remote_read: set[int] = field(default_factory=set)  # tickets whose remote answered this sweep
    ended_waits: set[int] = field(default_factory=set)  # tickets whose issue this sweep reads after a dated wait
    ended_wait_rereads: set[int] = field(default_factory=set)

    @classmethod
    def build(cls) -> "Context":
        return cls(
            now=timezone.now(),
            pending_asks=asks.pending_asks(),
            owner_questions=_owner_question_tickets(),
            core_halts={
                pk: question
                for question, subjects in halts.core_halt_questions()
                if question.answered_at is None
                for pk in subjects
            },
            drainable=stranded.candidates(),
        )


def started_tickets() -> list[Ticket]:
    """Every started author ticket (post-merge included, for the report) and every live reviewer ticket."""
    author = Q(role=Ticket.Role.AUTHOR, state__in=(*AUTHOR_STARTED, *POST_MERGE))
    return live_tickets(Ticket.objects.filter(author | reviewer_candidates()).order_by("pk"))


def rowless_author_tickets(states: tuple[str, ...] = AUTHOR_STARTED) -> list[Ticket]:
    """Live author tickets the factory expects a checkout for, with no worktree row recording one."""
    live = Ticket.objects.filter(role=Ticket.Role.AUTHOR, state__in=states, worktrees__isnull=True).order_by("pk")
    return [ticket for ticket in live if ticket.has_checkout_source]


def classify(ticket: Ticket, ctx: Context) -> Verdict | None:
    """``None`` for a reviewer ticket that never ran a review."""
    if ticket.role == Ticket.Role.AUTHOR and ticket.state in POST_MERGE:
        return Verdict(ticket, Kind.POST_MERGE, f"merged, delivery pending ({ticket.state})")
    if (active := _active_verdict(ticket)) is not None:
        return active
    if (parked := _parked_or_stranded(ticket, ctx)) is not None:
        return parked
    phase = phases.implied_phase(ticket)
    if phase is None:
        return None
    return _owed_verdict(ticket, phase, ctx)


def _owed_verdict(ticket: Ticket, phase: str, ctx: Context) -> Verdict:
    """A halt or a pending question is read first: an ended dated wait only replaces the stop and the plain start."""
    after_wait = ended_wait.ended_at(ticket, ctx.now) is not None and not ended_wait.left_to_the_usual_rules(ticket)
    newest = ticket.newest_task()
    cancel = (
        _cancelled_verdict(ticket, newest, phase) if newest is not None and ticket.newest_task_was_cancelled() else None
    )
    if cancel is not None and not (after_wait and cancel.settles_on_evidence):
        return cancel
    working = _working_verdict(ticket, phase, ctx)
    return _ended_wait_verdict(ticket, phase, ctx) if after_wait and working.kind is Kind.IDLE else working


def _ended_wait_verdict(ticket: Ticket, phase: str, ctx: Context) -> Verdict:
    """After a wait a person dated, an earlier stop no longer decides: the issue does, a few tickets per pass."""
    why = ended_wait.held_reason(ticket)
    # A second read has its own bound, so a row never read is not kept waiting behind the hourly re-reads.
    reads = ctx.ended_wait_rereads if why else ctx.ended_waits
    spent = len(reads) >= ended_wait.STARTS_PER_PASS
    if why and (spent or ended_wait.read_is_fresh(ticket, ctx.now)):
        return Verdict(ticket, Kind.WAITING, f"its dated wait ended and {why}", on_person=True)
    if spent:
        return Verdict(ticket, Kind.WAITING, "its dated wait ended; its issue is read in a later pass")
    reads.add(ticket.pk)
    return Verdict(ticket, Kind.IDLE, "its dated wait ended", phase, due=True, wait_ended=True)


def _active_verdict(ticket: Ticket) -> Verdict | None:
    """Busy while an active task can run; a ticket whose every active task an operator paused waits on that person."""
    active = list(ticket.tasks.filter(status__in=Task.Status.active()).order_by("pk"))
    if not active:
        return None
    running = next((task for task in active if not is_operator_paused(task)), None)
    if running is not None:
        return Verdict(ticket, Kind.BUSY, f"task {running.pk} ({running.phase}) is {running.status}")
    paused = active[0]
    return Verdict(ticket, Kind.WAITING, f"task {paused.pk} ({paused.phase}) is paused by an operator", on_person=True)


def classify_or_skip(ticket: Ticket, ctx: Context) -> Verdict | Unclassifiable | None:
    """``classify`` for a scan over many tickets: one that raises is logged and named, never aborting the rest."""
    try:
        return classify(ticket, ctx)
    except Exception as exc:
        logger.exception("Started ticket %s could not be classified", ticket.pk)
        if wait := owed_read.waiting(ticket, ctx.now):
            return waiting_verdict(ticket, wait)
        return Unclassifiable.of(ticket, exc)


def _cancelled_verdict(ticket: Ticket, newest: Task, phase: str) -> Verdict | None:
    """The sweep decides a cancel from the evidence; a dismissed card leaves it the decision, an answer is applied."""
    prior = asks.prior_ask(asks.ask_marker(ticket, asks.AskKind.CANCEL, newest.pk))
    if prior is not None and prior.dismissed_at is None:
        return None
    if settled := settled_by_its_cancel(newest):
        return Verdict(ticket, Kind.WAITING, settled, idle_since=phases.last_activity(ticket), settles_on_evidence=True)
    why = newest.failure_reason or "no reason recorded"
    return Verdict(
        ticket,
        Kind.CANCELLED,
        f"task {newest.pk} ({newest.phase}) was cancelled: {why}",
        phase,
        idle_since=phases.last_activity(ticket),
        anchor_pk=newest.pk,
    )


def _operational_verdict(ticket: Ticket, phase: str, ctx: Context) -> Verdict | None:
    newest = ticket.newest_task()
    failed = newest.attempts.effective().order_by("-pk").first() if newest else None
    if (
        newest
        and failed
        and newest.status == Task.Status.FAILED
        and infrastructure.halted_on_interruptions(newest, phase)
    ):
        return Verdict(
            ticket, Kind.HALTED, failed.error, phase, anchor_pk=failed.pk, operational_source=recovery.INTERRUPTION
        )
    if (
        newest
        and newest.status == Task.Status.FAILED
        and failed
        and recovery.halt_cause(Verdict(ticket, Kind.HALTED, failed.error, phase))[0]
    ):
        return Verdict(ticket, Kind.HALTED, failed.error, phase, anchor_pk=failed.pk)
    ask = ctx.pending_asks.get(ticket.pk)
    if ask is not None and ask.kind is asks.AskKind.HALT and (cause := recovery.question_cause(ask.question)):
        return Verdict(
            ticket,
            Kind.HALTED,
            str(ask.question.evidence.get("failure") or ask.question.question),
            phase,
            operational_source=cause,
        )
    recorded = recovery.states(ticket)
    completed = recovery.successful_tasks(ticket) if recorded else set()
    for cause, state in recorded.items():
        if cause == "remote" and ticket.pk in ctx.remote_read:
            continue
        if state.get("failure") and state.get("task") not in completed:
            return Verdict(ticket, Kind.HALTED, state["failure"], phase, operational_source=cause)
    return None


def _blocker_verdict(ticket: Ticket) -> Verdict | None:
    blocker = Blocker.read(ticket)
    if blocker is None or not blocker.stands(ticket):
        return None
    return Verdict(ticket, Kind.WAITING, f"its {blocker.phase} venue limit repeated; the health view names the blocker")


def _rewrite_verdict(ticket: Ticket) -> Verdict | None:
    newest = ticket.newest_task()
    if newest is None or not rewrite_owed(newest):
        return None
    return Verdict(ticket, Kind.WAITING, f"task {newest.pk} ({newest.phase}) is reopened to rewrite its refused output")


def _working_verdict(ticket: Ticket, phase: str, ctx: Context) -> Verdict:
    if early := _blocker_verdict(ticket) or _rewrite_verdict(ticket) or _operational_verdict(ticket, phase, ctx):
        return early
    anchor = Anchor.read(ticket)
    since = anchor.at if anchor else None
    attempts = phases.phase_attempts(ticket, phase, since=since)
    last = phases.last_activity(ticket)
    budget = phases.halt_reason(ticket, attempts, phase, since=since)
    halt = budget.reason if budget else ""
    core_halt = ctx.core_halts.get(ticket.pk)
    # A shared core question can remain pending for another ticket after this one reworked.
    handled = investigation.started_at(ticket, anchor) or (anchor.at if anchor else None)
    if not halt and core_halt is not None and (handled is None or core_halt.created_at > handled):
        halt = core_halt.question
    anchor_pk = attempts[-1].pk if attempts else 0
    stopped = investigation.finished(ticket, anchor)
    if stopped and (not halt or investigation.outcome(ticket, anchor) is investigation.Outcome.UNDECIDED):
        halt, anchor_pk = investigation.why(stopped), stopped.pk
    if halt:
        prior = asks.prior_ask(asks.ask_marker(ticket, asks.AskKind.HALT, anchor_pk))
        if prior is not None and prior.dismissed_at is None and prior.applied_at is None:
            return Verdict(
                ticket, Kind.WAITING, f"owner question #{prior.pk} is pending or its answer is applied", on_person=True
            )
        return Verdict(
            ticket,
            Kind.HALTED,
            halt,
            phase,
            idle_since=last,
            anchor_pk=anchor_pk,
            stall=budget.stall if budget else None,
        )
    since = waits.unexplained_since(ticket, last, ctx.now)
    if failing := _failing_reason(ticket, attempts, phase):
        return Verdict(ticket, Kind.IDLE, failing, phase, idle_since=since, due=True)
    if last is None:
        return Verdict(ticket, Kind.IDLE, "no recorded activity", phase, due=True)
    due = ctx.now - last >= IDLE_GRACE
    reason = f"no task since {last:%Y-%m-%d %H:%M} UTC" + ("" if due else ", inside the idle grace")
    return Verdict(ticket, Kind.IDLE, reason, phase, idle_since=since, due=due)


def _failing_reason(ticket: Ticket, attempts: list[TaskAttempt], phase: str) -> str:
    """Why the ticket is owed *phase* now rather than after the idle grace, or ''."""
    if phases.is_failing(ticket, attempts, phase):
        return f"its last {phase} attempt failed"
    newest = ticket.newest_task()
    if (
        newest is None
        or newest.status != Task.Status.FAILED
        or HALT_STAMP not in newest.execution_reason
        or normalize_phase(newest.phase) not in set(phases.STATE_PHASE.values()) - {normalize_phase(phase)}
    ):
        return ""
    return f"its last task ({newest.phase}) failed for good and no {phase} task follows it"


def _parked_cause(ticket: Ticket) -> str:
    return next((cause for cause, state in recovery.states(ticket).items() if state.get("parked")), "")


def _remote_cooling(ticket: Ticket, now: dt.datetime) -> bool:
    after = recovery.states(ticket).get("remote", {}).get("after")
    return bool(after and now < dt.datetime.fromisoformat(after))


def _parked_or_stranded(ticket: Ticket, ctx: Context) -> Verdict | None:
    if cause := _parked_cause(ticket):
        return _parked_push(ticket, ctx) or Verdict(
            ticket, Kind.WAITING, f"parked after operational recovery ({cause})"
        )
    if recorded := waits.recorded(ticket, ctx.now):
        return waiting_verdict(ticket, recorded)
    wait = _owner_wait(ticket, ctx)
    drain = _stranded_verdict(ticket, ctx, hold_drifted=wait is not None)
    if drain is not None and drain.publishes:
        return drain
    if wait is not None:
        return waiting_verdict(ticket, wait, unreadable=drain.unreadable if drain else ())
    if drain is not None:
        return drain
    return _review_verdict(ticket)


def _parked_push(ticket: Ticket, ctx: Context) -> Verdict | None:
    """The drain's reading of a park it may push again; a landed push or an unreadable remote is left to the park."""
    if not recovery.drains_again(ticket):
        return None
    drain = _stranded_verdict(ticket, ctx, hold_drifted=True)
    if drain is None or drain.kind is Kind.UNREADABLE or (drain.push is not None and drain.push.landed):
        return None
    return drain


def waiting_verdict(ticket: Ticket, wait: Wait, *, unreadable: tuple[Unreadable, ...] = ()) -> Verdict:
    return Verdict(
        ticket,
        Kind.WAITING,
        wait.reason,
        idle_since=wait.since,
        on_person=wait.on_person,
        unreadable=unreadable,
        renewed=wait.since is not None,
    )


def _stranded_verdict(ticket: Ticket, ctx: Context, *, hold_drifted: bool) -> Verdict | None:
    """Finished commits a slot left on no remote: held by a push in flight, else owed a push."""
    candidates = ctx.drainable.get(ticket.pk, [])
    if not candidates:
        return None
    interrupted = PushJob.latest(ticket.pk, task_path=push_job.push_interrupted_work.module_path)
    if interrupted is not None and interrupted.outstanding:
        reason = f"the push of an interrupted run's committed work is queued or running (job {interrupted.id[:8]})"
        return Verdict(ticket, Kind.WAITING, reason)
    job = PushJob.latest(ticket.pk)
    held = _push_in_flight_or_recorded(ticket, job) if job is not None else None
    if held is None and _remote_cooling(ticket, ctx.now):
        return Verdict(ticket, Kind.WAITING, "operational remote recovery cooling down")
    if held is not None:
        return held
    if hold_drifted:
        # a drifted checkout cannot publish, so it is held unread while the others are read
        candidates = [checkout for checkout in candidates if not checkout.drift]
    return _owed_a_push(ticket, candidates, job, ctx.remote_read) if candidates else None


def _push_in_flight_or_recorded(ticket: Ticket, job: PushJob) -> Verdict | None:
    """A queued or running push holds the ticket; a finished one is acted on once."""
    if job.outstanding:
        return Verdict(ticket, Kind.WAITING, f"the push of its finished work is queued or running (job {job.id[:8]})")
    if not job.owes_outcome(ticket):
        return None
    reason = f"job {job.id[:8]} " + ("pushed its finished work" if job.landed else f"was refused: {job.refusal}")
    reason += " (" + ", ".join(stranded.branch_and_head(p["branch"], p["sha"]) for p in job.pushes) + ")"
    reason += f" (recorded on the way: {job.notes})" if job.notes else ""
    return Verdict(ticket, Kind.STRANDED, reason, idle_since=phases.last_activity(ticket), push=job)


def _owed_a_push(
    ticket: Ticket, candidates: list[stranded.Checkout], job: PushJob | None, remote_read: set[int]
) -> Verdict | None:
    if job is not None and job.pushes:
        heads = [(checkout.branch, checkout.head) for checkout in candidates]
        shas = {sha for _, sha in heads}
        if "" not in shas and job.cooling(shas):
            work = ", ".join(starmap(stranded.branch_and_head, heads))
            return _cooling_push(ticket, job, work)
    readings = [checkout.inspect() for checkout in candidates]
    found = [reading for reading in readings if isinstance(reading, Unpushed)]
    unreadable = [reading for reading in readings if isinstance(reading, Unreadable)]
    merged = tuple(reading for reading in readings if isinstance(reading, MergedAtHead))
    if not unreadable:
        remote_read.add(ticket.pk)
    if merged and not found and not unreadable:
        reason = "; ".join(f"{m.branch} was merged on the forge at its head {m.sha[:8]}" for m in merged)
        return Verdict(ticket, Kind.STRANDED, reason, idle_since=phases.last_activity(ticket), merged=merged)
    if not found:
        return _unreadable_verdict(ticket, unreadable)
    if job is not None and job.cooling({unpushed.sha for unpushed in found}):
        work = ", ".join(stranded.branch_and_head(u.branch, u.sha) for u in found)
        return _cooling_push(ticket, job, work)
    reason = "; ".join(f"{len(u.commits)} commit(s) of {u.branch} are on no remote" for u in found)
    return Verdict(ticket, Kind.STRANDED, reason, idle_since=phases.last_activity(ticket), checkouts=tuple(found))


def _cooling_push(ticket: Ticket, job: PushJob, work: str) -> Verdict:
    refused = f"{job.finished_at:%Y-%m-%d %H:%M} UTC"
    return Verdict(
        ticket,
        Kind.WAITING,
        f"the push of {work} was refused at {refused}; it is tried again later",
        on_person=True,
    )


def unreadable_reason(unreadable: Iterable[Unreadable]) -> str:
    return "; ".join(
        f"the remote of {stranded.branch_and_head(u.branch, u.sha)} could not be read: {u.failure}" for u in unreadable
    )


def _unreadable_verdict(ticket: Ticket, unreadable: list[Unreadable]) -> Verdict | None:
    """A remote nobody could read is never read as published: the branch, head and git's message are named."""
    if not unreadable:
        return None
    return Verdict(
        ticket,
        Kind.UNREADABLE,
        unreadable_reason(unreadable),
        idle_since=phases.last_activity(ticket),
        unreadable=tuple(unreadable),
    )


def _owner_wait(ticket: Ticket, ctx: Context) -> Wait | None:
    ask = ctx.pending_asks.get(ticket.pk)
    if ask is not None and (ask.kind is not asks.AskKind.HALT or not recovery.question_cause(ask.question)):
        return Wait(
            f"owner question #{ask.question.pk} ({ask.kind}) pending; the card is bumped until it is answered",
            on_person=True,
        )
    question = ctx.owner_questions.get(ticket.pk)
    if question is not None:
        return Wait(f"owner question #{question} pending", on_person=True)
    if ticket.role == Ticket.Role.AUTHOR and ticket.state == Ticket.State.SELF_REVIEWED:
        held = shipping_hold.Held.of(ticket)
        if held:
            return Wait(f"held after review: {held.reason}")
    return waits.hold_wait(ticket)


def _review_verdict(ticket: Ticket) -> Verdict | None:
    """An open PR waits on its reviewers; an in-review ticket with none is settled on its evidence."""
    if ticket.role != Ticket.Role.AUTHOR or ticket.state not in phases.IN_REVIEW:
        headless = _headless_review_wait(ticket)
        return waiting_verdict(ticket, Wait(headless)) if headless else None
    if phases.implied_phase(ticket) == "e2e":
        return None
    pr = PullRequest.objects.live().filter(ticket=ticket).order_by("-pk").first()
    if pr is None:
        reason = f"{ticket.state} with no live PR recorded; its evidence settles it"
        return Verdict(ticket, Kind.WAITING, reason, idle_since=phases.last_activity(ticket), settles_on_evidence=True)
    return waiting_verdict(ticket, Wait(f"PR {pr.url} is {pr.state}", on_person=True))


def _headless_review_wait(ticket: Ticket) -> str:
    phase = phases.implied_phase(ticket)
    claim = phases.rearming_claim(ticket) if phase and phases.is_headless_review(ticket, phase) else None
    if claim is None:
        return ""
    return (
        f"review claim {claim.pk} (head {claim.head_sha[:8]}, attempt {claim.attempts} of {MAX_DISPATCH_ATTEMPTS}) "
        "can still be re-armed; the own-MR merge scanner re-arms it when the posture allows egress"
    )


def _owner_question_tickets() -> dict[int, int]:
    rows = list(
        DeferredQuestion.pending()
        .filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        .exclude(dedupe_marker__startswith=asks.ASK_PREFIX)
    )
    index = SubjectIndex.build(rows)
    return {
        pk: row.pk
        for row in rows
        if not recovery.owner_question_problems(row)
        for pk in index.ticket_ids_for(row) or ()
    }
