"""What a started ticket's rows, checkouts and issue say before a card is raised, and settling it when they say done."""

import datetime as dt
import logging
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from typing import TypedDict

from django.db import transaction
from django.utils import timezone
from django_fsm import can_proceed

from teatree.backends.issue_reads import issue_close_verdict
from teatree.core.backend_protocols import IssueOpenState
from teatree.core.forge_url import is_loop_row_url
from teatree.core.gates.merge_evidence_gate import record_confirmed_forge_merge
from teatree.core.merge.last_merged_pr import last_merged_pr
from teatree.core.merge.partial_merge import read_merged_pr_at
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.question_card import counted
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, SUPERSEDED_PREFIX, FailureKind
from teatree.core.models import ImplementedIssueMarker, PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.owner_card_subject import ticket_title
from teatree.core.models.task_cancel_source import cancel_said_stop, cancel_source
from teatree.core.models.ticket_ledger import all_merges_reopened_over
from teatree.core.notify import resolve_owner_dm_backend
from teatree.core.overlay_loader import get_overlay
from teatree.core.owner_question_message import closed_message, replace_root
from teatree.core.worktree.branch_landed import branch_content_landed_on_base
from teatree.started_tickets import asks, halts, phases, stranded
from teatree.started_tickets.evidence import Answer as ForgeAnswer
from teatree.started_tickets.evidence import forge_finding
from teatree.started_tickets.issue_ref import IssueRef
from teatree.utils import git
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)

SETTLED_KEY = "factory_started_ticket_settled"
RESOLVER_ID = "factory started-ticket evidence"
_MR_STATE_WORDS = {
    PullRequest.State.OPEN: "open",
    PullRequest.State.MERGED: "merged",
    PullRequest.State.CLOSED: "closed unmerged",
}


class IssueState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    GONE = "deleted"
    NONE = "none"
    UNKNOWN = "unread"


class MergeState(StrEnum):
    """What the forge says about merged work: nothing past it, more still owed, or no answer."""

    NOT_READ = "not read"
    COMPLETE = "complete"
    MORE_OWED = "more owed"
    UNREAD = "unread"


class Settlement(StrEnum):
    MERGED = "merged"
    RETIRED = "retired"
    LANDED = "landed"


@dataclass(frozen=True, slots=True)
class LastTask:
    phase: str
    outcome: str
    ended_at: dt.datetime | None
    why: str
    cancelled: bool
    system_cancel: bool
    said_stop: bool = False
    pk: int = 0

    def step_words(self) -> str:
        when = f" on {self.ended_at:%d %b at %H:%M} UTC" if self.ended_at else ""
        return f"the last step, {self.phase}, {self.outcome}{when}"

    def words(self) -> str:
        return f"{self.step_words()} ({self.why})" if self.why else self.step_words()


class EvidenceProof(TypedDict):
    """The evidence as a card stores it: every value is text, a flag, a count or a list of text."""

    title: str
    state: str
    issue: str
    merge_requests: list[str]
    reopened_over_merges: bool
    on_main: bool
    unpushed: int
    dirty: list[str]
    last_task: str
    merge: str
    branches: str


@dataclass(frozen=True, slots=True)
class Evidence:
    """Every reading is local or one issue read; an unreadable source never reads as done."""

    title: str
    state: str
    author: bool
    issue_url: str
    issue: IssueState
    merge_requests: tuple[str, ...]
    reopened_over_merges: bool
    on_main: bool
    unpushed: int
    dirty: tuple[str, ...]
    last_task: LastTask | None
    merge: MergeState = MergeState.NOT_READ
    merge_reason: str = ""
    branches: ForgeAnswer | None = None
    unseen_work: tuple[str, ...] = ()
    tracked: bool = True
    active_tasks: int = 0
    unshipped: tuple[tuple[str, str], ...] = ()

    @property
    def all_merged(self) -> bool:
        return (
            bool(self.merge_requests)
            and all(state == PullRequest.State.MERGED for state in self.merge_requests)
            and not self.reopened_over_merges
        )

    @property
    def open_merge_request(self) -> bool:
        return PullRequest.State.OPEN in self.merge_requests

    @property
    def issue_finished(self) -> bool:
        return self.issue in {IssueState.CLOSED, IssueState.GONE}

    @property
    def work_kept_locally(self) -> bool:
        return self.unpushed != 0 or bool(self.dirty)

    @property
    def could_settle(self) -> bool:
        """Nothing local or open stands in the way, so the forge is worth reading for a settlement."""
        candidate = self.all_merged or self.issue_finished or self.on_main
        return self.author and candidate and not self.work_kept_locally and not self.open_merge_request

    @property
    def cancelled_for_good(self) -> bool:
        """Its last step was cancelled with a stop or a successor named, or by the system with no issue asking."""
        last = self.last_task
        return last is not None and (last.said_stop or (last.system_cancel and self.issue is IssueState.NONE))

    @property
    def nothing_owed(self) -> bool:
        """Nothing asks for the work any more and none of it can exist only in a checkout, here or elsewhere."""
        if not (self.author and self.tracked) or self.work_kept_locally or self.unseen_work:
            return False
        return (self.cancelled_for_good or self.state in phases.IN_REVIEW) and self._unshipped

    @property
    def owes_merge_request(self) -> bool:
        """The forge holds a branch of the ticket no request carries, none is recorded, and nothing local stands by."""
        owed = self.branches is ForgeAnswer.SHIPPABLE and bool(self.unshipped) and not self.merge_requests
        return owed and self.author and self.tracked and not (self.work_kept_locally or self.unseen_work)

    @property
    def _unshipped(self) -> bool:
        """No merge request is open or merged, and with none recorded the forge holds no unmerged branch either."""
        if self.merge_requests:
            return all(state == PullRequest.State.CLOSED for state in self.merge_requests)
        return self.branches is ForgeAnswer.NOTHING

    @property
    def reads_forge(self) -> bool:
        """A settlement may follow, so the ticket's branches are read on the forge."""
        recordless = not self.merge_requests and (self.cancelled_for_good or self.state in phases.IN_REVIEW)
        retirable = recordless and self.author and self.tracked and not (self.work_kept_locally or self.unseen_work)
        return self.could_settle or retirable

    @property
    def settlement(self) -> Settlement | None:
        """Settle only on definite reads, and never over work that exists in a checkout alone."""
        if (settled := self._forge_settlement) is not None:
            return settled
        return Settlement.RETIRED if self.nothing_owed else None

    @property
    def _forge_settlement(self) -> Settlement | None:
        if not self.could_settle or self.branches in {None, ForgeAnswer.UNKNOWN}:
            return None
        merged = PullRequest.State.MERGED in self.merge_requests
        if merged and self.merge in {MergeState.NOT_READ, MergeState.UNREAD}:
            return None
        if self.all_merged and self.merge is MergeState.COMPLETE and self.branches is ForgeAnswer.NOTHING:
            return Settlement.MERGED
        if self.issue_finished:
            return Settlement.RETIRED
        if self.on_main and self.branches is ForgeAnswer.NOTHING and self.merge is not MergeState.MORE_OWED:
            return Settlement.LANDED
        return None

    @property
    def wanted(self) -> bool:
        """Work is still wanted: a merge request is open, work sits in the checkout, or the issue still asks for it."""
        return (
            self.open_merge_request
            or self.unpushed > 0
            or bool(self.dirty)
            or self.merge is MergeState.MORE_OWED
            or (self.branches is ForgeAnswer.SHIPPABLE and not self.issue_finished)
            or self.issue in {IssueState.OPEN, IssueState.NONE}
        )

    @property
    def settlement_unread(self) -> bool:
        """A settlement looks possible but a forge read it depends on failed."""
        failed = self.branches is ForgeAnswer.UNKNOWN or self.merge is MergeState.UNREAD
        return self.could_settle and failed

    @property
    def unread(self) -> bool:
        """A forge read that could change the decision failed, or nothing says either way: read again, do nothing."""
        return self.settlement_unread or not self.wanted

    @property
    def owner_choice(self) -> bool:
        """A person stopped the work and only the issue still asks for it: whether it is wanted is a business call."""
        nothing_shipped = not self.merge_requests and self.unpushed == 0 and not self.dirty
        last = self.last_task
        by_person = last is not None and last.cancelled and not last.system_cancel
        return by_person and nothing_shipped and self.merge is not MergeState.MORE_OWED

    def merge_request_words(self) -> str:
        if not self.merge_requests:
            return "it has no merge request"
        words = [_MR_STATE_WORDS.get(state, state) for state in self.merge_requests]
        if len(words) == 1:
            return f"its merge request is {words[0]}"
        counted = ", ".join(f"{words.count(word)} {word}" for word in dict.fromkeys(words))
        return f"its {len(words)} merge requests: {counted}"

    def issue_words(self) -> str:
        return {
            IssueState.OPEN: "its issue is open",
            IssueState.CLOSED: "its issue is closed",
            IssueState.GONE: "its issue was deleted on the forge",
            IssueState.NONE: "it has no forge issue",
            IssueState.UNKNOWN: "its issue could not be read",
        }[self.issue]

    def missing_words(self) -> str:
        if self.work_kept_locally:
            return self._checkout_words()
        if self.on_main:
            return "its change is already on main"
        if self.open_merge_request:
            return "its open merge request is not merged"
        if self.merge is MergeState.MORE_OWED and self.merge_reason:
            return self.merge_reason
        return "no merge request carries the work now" if self.merge_requests else "nothing was shipped yet"

    def _checkout_words(self) -> str:
        if self.unpushed > 0:
            return f"{counted(self.unpushed, 'commit')} {'sits' if self.unpushed == 1 else 'sit'} only in its checkout"
        return "its checkout could not be read" if self.unpushed < 0 else "its checkout holds uncommitted changes"

    def facts(self, kind: asks.AskKind) -> tuple[str, ...]:
        last = self.last_task.step_words() if self.last_task else "no step ran yet"
        return (
            one_sentence(f"The ticket is in state {_words(self.state)} and {self.merge_request_words()}"),
            one_sentence(f"Of what ran, {last}"),
            one_sentence(f"Besides, {self.issue_words()}, and what seems missing: {self.missing_words()}"),
            one_sentence(self.why_asking(kind)),
        )

    def why_asking(self, kind: asks.AskKind) -> str:
        if self.owner_choice:
            cause = f"a person cancelled its last step while {self.issue_words()}, so only you know if it is wanted"
        elif kind is asks.AskKind.CANCEL:
            cause = "nothing asks for its work any more, but some of it may exist only in a checkout"
        else:
            cause = f"it kept stopping after the factory's own retries while {self.missing_words()}"
        return f"The factory asks because {cause}"

    def summary(self) -> str:
        """The evidence in one line, for the reason of the task that carries the work on."""
        last = self.last_task.words() if self.last_task else "no step ran yet"
        return f"{self.head()}; {last}; {self.issue_words()}; {self.missing_words()}."

    def head(self) -> str:
        name = f"<{self.issue_url}|{self.title}>" if self.issue_url else self.title
        return f"{name}: state {_words(self.state)}; {self.merge_request_words()}"

    def quotes(self) -> tuple[str, ...]:
        """The one-line evidence the owner reads, longest first, so the card gate can keep the richest that fits."""
        last = self.last_task.words() if self.last_task else "no step ran yet"
        head = self.head()
        return (
            f"{head}; {last}; {self.issue_words()}; {self.missing_words()}.",
            f"{head}; {last}; {self.missing_words()}.",
            f"{head}; {self.issue_words()}; {self.missing_words()}.",
            f"{head}.",
        )

    def proof(self) -> "EvidenceProof":
        return {
            "title": self.title,
            "state": self.state,
            "issue": str(self.issue),
            "merge_requests": list(self.merge_requests),
            "reopened_over_merges": self.reopened_over_merges,
            "on_main": self.on_main,
            "unpushed": self.unpushed,
            "dirty": list(self.dirty),
            "last_task": self.last_task.words() if self.last_task else "",
            "merge": f"{self.merge}: {self.merge_reason}" if self.merge_reason else str(self.merge),
            "branches": str(self.branches) if self.branches else "not read",
        }


def gather(ticket: Ticket, *, confirm_merge: bool = True) -> Evidence:
    """Read outside any write window; *confirm_merge* records the forge's merged commit, so a dry run turns it off."""
    checkouts = stranded.checkouts_of(ticket)
    unpushed, dirty = stranded.unpushed_and_dirty(checkouts)
    found = Evidence(
        title=card_title(ticket),
        state=ticket.state,
        author=ticket.role == Ticket.Role.AUTHOR,
        issue_url=ticket.issue_url,
        issue=_issue_state(ticket),
        merge_requests=tuple(PullRequest.objects.filter(ticket=ticket).order_by("pk").values_list("state", flat=True)),
        reopened_over_merges=all_merges_reopened_over(ticket),
        on_main=_all_landed(checkouts),
        unpushed=unpushed,
        dirty=dirty,
        last_task=_last_task(ticket),
        unseen_work=stranded.unseen_work(ticket),
        tracked=not is_loop_row_url(ticket.issue_url),
        active_tasks=ticket.tasks.filter(status__in=Task.Status.active()).count(),
    )
    if not found.reads_forge:
        return found
    finding = forge_finding(ticket)
    read = replace(found, branches=finding.answer, unshipped=finding.unshipped)
    if not confirm_merge:
        return read
    if PullRequest.State.MERGED not in found.merge_requests:
        return replace(read, merge=MergeState.NOT_READ)
    merge, reason = _merge_state(ticket)
    return replace(read, merge=merge, merge_reason=reason)


def _merge_state(ticket: Ticket) -> tuple[MergeState, str]:
    """The merge read with why work is still owed: complete only when it delivers the issue; a failed read is unread."""
    if not record_confirmed_forge_merge(ticket):
        return MergeState.UNREAD, ""
    reading, _url = read_merged_pr_at(ticket, last_merged_pr(ticket))
    if reading.unreadable:
        return MergeState.UNREAD, reading.unreadable
    if refusal := reading.settlement_refusal(ticket):
        return MergeState.MORE_OWED, refusal
    if reading.leaves_remainder:
        return MergeState.MORE_OWED, f"its merge left {counted(len(reading.unmet), 'item')} open"
    return MergeState.COMPLETE, ""


def card_title(ticket: Ticket) -> str:
    raw = ticket_title(ticket).strip()
    return " ".join(raw.split()).rstrip(".") or "the unnamed ticket"


def settle(ticket: Ticket, evidence: Evidence) -> str | None:
    """Move a ticket the evidence calls done to its terminal state, retire its tasks and close its cards."""
    if (settlement := evidence.settlement) is None:
        return None
    why = _settled_why(settlement, evidence)
    proof = {"as": str(settlement), "why": why, "at": timezone.now().isoformat(), "evidence": evidence.proof()}
    try:
        with transaction.atomic():
            locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
            if _rows_of(locked) != _rows_read(evidence):
                logger.info("Ticket %s changed since its evidence was read; it is not settled", ticket.pk)
                return None
            transition = locked.reconcile_merged if settlement is Settlement.MERGED else locked.ignore
            if not can_proceed(transition):
                return None
            # Only the work owed before the settlement is retired; what the terminal state schedules stays.
            leftover = list(locked.tasks.filter(status__in=Task.Status.active()))
            if settlement is Settlement.RETIRED:
                # Before the transition: IGNORED completes a claim still in flight, and a completed marker stays.
                ImplementedIssueMarker.objects.decline(locked.issue_url, locked.overlay, ticket=locked)
            transition()
            locked.save()
            locked.merge_extra(set_keys={SETTLED_KEY: proof})
            if settlement is Settlement.LANDED:
                _mark_implemented(locked)
            cancelled = _retire_tasks(leftover, why)
            closed = close_cards(locked, why)
            locked.append_context(f"Settled by the started-ticket ladder as {settlement}: {why}")
    except InvalidTransitionError as exc:
        logger.info("Ticket %s was not settled as %s: %s", ticket.pk, settlement, exc)
        return None
    ticket.refresh_from_db()
    return f"settled the ticket as {settlement} ({why}); retired {cancelled} task(s), closed {closed} card(s)"


def describe(evidence: Evidence) -> str | None:
    """What a dry run would settle; merged work counts as confirmed because a dry run records no forge merge."""
    merged = PullRequest.State.MERGED in evidence.merge_requests
    assumed = replace(evidence, merge=MergeState.COMPLETE if merged else MergeState.NOT_READ)
    if (settlement := assumed.settlement) is None:
        return None
    owed_more = replace(evidence, merge=MergeState.MORE_OWED).settlement
    once = ", once the forge confirms the merge left nothing out" if merged and owed_more is not settlement else ""
    return f"would settle the ticket as {settlement}{once} ({_settled_why(settlement, evidence)})"


def close_cards(ticket: Ticket, why: str) -> int:
    """Dismiss the ticket's pending cards with the reason, so no reminder fires, and close the posted copies."""
    rows = [
        *DeferredQuestion.pending().filter(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:"),
        *(question for question, subjects in halts.core_halt_questions() if set(subjects) == {ticket.pk}),
    ]
    return sum(close_card(row, f"the ticket is settled: {why}", line=f"Closed by the factory: {why}.") for row in rows)


def close_card(row: DeferredQuestion, reason: str, *, line: str) -> bool:
    """Dismiss one pending card with *reason*, so no reminder fires, and edit its posted copy to say *line*."""
    if row.answered_at is not None or row.dismissed_at is not None:
        return False
    row.mark_stale(reason, resolver_id=RESOLVER_ID)
    if row.slack_ts:
        transaction.on_commit(partial(_close_posted, row.pk, line))
    return True


def _close_posted(question_pk: int, line: str) -> None:
    backend, _reason = resolve_owner_dm_backend()
    row = DeferredQuestion.objects.filter(pk=question_pk).first()
    if backend is not None and row is not None:
        replace_root(row, closed_message(row, line), backend)


def _settled_why(settlement: Settlement, evidence: Evidence) -> str:
    if settlement is Settlement.RETIRED and evidence.nothing_owed:
        last = evidence.last_task
        cause = last.words() if evidence.cancelled_for_good and last else evidence.merge_request_words()
        return f"{cause}; {evidence.issue_words()}; nothing of it is kept only in a checkout"
    if settlement is Settlement.MERGED:
        return "every merge request of it is merged"
    if settlement is Settlement.LANDED:
        return "its change is already on main and no merge request is open"
    return f"{evidence.issue_words()} and no merge request is open"


def _mark_implemented(ticket: Ticket) -> None:
    """Work that landed on main keeps intake off its still-open issue, as a finished ticket does."""
    if ticket.role != Ticket.Role.AUTHOR or not ticket.issue_url:
        return
    ImplementedIssueMarker.objects.update_or_create(
        issue_url=ticket.issue_url,
        overlay=ticket.overlay,
        defaults={"state": ImplementedIssueMarker.State.COMPLETED, "ticket": ticket},
    )


def _retire_tasks(tasks: list[Task], why: str) -> int:
    for task in tasks:
        task.fail(reason=f"{SUPERSEDED_PREFIX}the ticket is settled: {why}", by_holder=False)
    return len(tasks)


def _issue_state(ticket: Ticket) -> IssueState:
    if ticket.remote_missing:
        return IssueState.GONE
    if not ticket.issue_url or IssueRef.of(ticket) is None:
        return IssueState.NONE
    try:
        verdict = issue_close_verdict(get_overlay(ticket.overlay), ticket.issue_url)
    except Exception:
        logger.warning("The issue of ticket %s could not be read", ticket.pk, exc_info=True)
        return IssueState.UNKNOWN
    return {IssueOpenState.OPEN: IssueState.OPEN, IssueOpenState.CLOSED: IssueState.CLOSED}.get(
        verdict.state, IssueState.UNKNOWN
    )


def _rows_of(ticket: Ticket) -> tuple[object, ...]:
    """What settling depends on in the database, read again under the ticket's lock."""
    merge_requests = tuple(PullRequest.objects.filter(ticket=ticket).order_by("pk").values_list("state", flat=True))
    newest = ticket.newest_task()
    active = ticket.tasks.filter(status__in=Task.Status.active()).count()
    return (
        ticket.state,
        ticket.remote_missing,
        merge_requests,
        all_merges_reopened_over(ticket),
        newest and newest.pk,
        active,
    )


def _rows_read(found: Evidence) -> tuple[object, ...]:
    last = found.last_task
    return (
        found.state,
        found.issue is IssueState.GONE,
        found.merge_requests,
        found.reopened_over_merges,
        last and last.pk,
        found.active_tasks,
    )


class _Landing(StrEnum):
    LANDED = "landed"
    NO_OWN_COMMITS = "no commits of its own"
    NOT_LANDED = "not landed"


def _all_landed(checkouts: list[stranded.Checkout]) -> bool:
    """Some checkout's own commits are on main and none holds commits that are not; one checkout is never enough."""
    landings = {_landing(str(checkout.path), checkout.branch) for checkout in checkouts}
    return _Landing.LANDED in landings and _Landing.NOT_LANDED not in landings


def _landing(path: str, branch: str) -> _Landing:
    """Whether the branch's own commits are in the default branch, merged or squashed; unreadable is not landed."""
    if not (default := default_branch_or_empty(path)):
        return _Landing.NOT_LANDED
    target = f"origin/{default}"
    try:
        head = git.run_strict(repo=path, args=["rev-parse", branch])
        first_parent = git.run_strict(repo=path, args=["rev-list", "--first-parent", target]).split()
    except (CommandFailedError, RuntimeError, OSError):
        return _Landing.NOT_LANDED
    if head in first_parent:
        return _Landing.NO_OWN_COMMITS
    if git.check(repo=path, args=["merge-base", "--is-ancestor", head, target]):
        return _Landing.LANDED
    return _Landing.LANDED if branch_content_landed_on_base(path, branch, target) else _Landing.NOT_LANDED


def _last_task(ticket: Ticket) -> LastTask | None:
    task = ticket.newest_task()
    if task is None:
        return None
    attempt = TaskAttempt.objects.effective().filter(task=task).order_by("-pk").first()
    ended = attempt.ended_at if attempt and attempt.ended_at else task.created_at
    cancelled = task.failure_kind == FailureKind.CANCELLED or task.failure_reason.startswith(CANCELLED_PREFIX)
    if task.status == Task.Status.COMPLETED:
        outcome, why = "finished", ""
    elif cancelled:
        outcome, why = "was cancelled", _reason(task.failure_reason.removeprefix(CANCELLED_PREFIX))
    elif task.status == Task.Status.FAILED:
        outcome, why = "failed", _reason(task.failure_reason or (attempt.error if attempt else ""))
    else:
        outcome, why, ended = f"is {_words(task.status)}", "", None
    return LastTask(
        phase=task.phase or "work",
        outcome=outcome,
        ended_at=ended,
        why=why,
        cancelled=cancelled,
        system_cancel=cancelled and cancel_source(task) == "system",
        said_stop=cancelled and cancel_said_stop(task),
        pk=task.pk,
    )


def _reason(text: str) -> str:
    return one_sentence(text).rstrip(".") if text.strip() else ""


def _words(value: str) -> str:
    return value.replace("_", " ")
