"""The registry of automated drains over the pending ``DeferredQuestion`` backlog.

Without a drain a row waits on a human answering one at a time. The sweep runs in two
stages, and the split is the whole design:

* **subject stage** — resolvers that can name the question's SUBJECT and read its
    state. ``DRAIN`` only when every subject ticket is terminal (the answer could then
    only ever be "ignore"); ``KEEP`` when one is still live; no decision at all when no
    subject is derivable. The guard is conservative — a live
    or undeterminable subject is never dropped. "Terminal" differs by audience: an internal
    row uses ``Ticket.settled_states()``, the population ``transient_requeue`` stops
    retrying bar a delivered review a push re-armed, so PR_OPENED ends it; an owner row
    drains only through the ``subject_terminal`` :data:`~teatree.core.question_heal.HEAL_CHECKS` entry over
    :func:`~teatree.core.models.question_subject.finished_subject_reason`, because a
    PR_OPENED review is still the owner's to decide. Three later resolvers read facts the FSM
    state cannot carry — a subject whose pull requests have all settled, an owner card
    whose recorded pull request has settled, and a parked lane that has since re-run to completion —
    and all three are POSITIVE-ONLY: short of proof they answer nothing at all, so they add
    drains without ever suppressing one.
    The :data:`~teatree.core.question_heal.HEAL_CHECKS` resolvers are positive-only too:
    each drains a row whose trigger it can prove has healed.
* **backstop stage** — runs on every row the subject stage did NOT drain, including one it
    explicitly kept, so a KEEP is not a licence to sit forever. Past the age ceiling it
    records an escalation, which is a state transition and not a resolution; the stamp is
    shown by ``t3 <overlay> questions list``. That ladder is BOUNDED: at
    :data:`MAX_ESCALATIONS` the row is drained STALE with the count and age that decided
    it, because the escalation window rate-limits re-asking without ever ending it.

Both stages read one :class:`SweepContext`, built once per sweep.

Per pending row, :func:`question_reachability` measures which resolvers can decide it
right now. A row no resolver can decide is the gap.

Lives in ``teatree.loop`` (orchestration): it composes the ``DeferredQuestion`` domain
model with the subject derivation and the effective-settings read, and it is driven from
the tick recovery sweep.
"""

import logging
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from django.utils import timezone

from teatree.core.answering.question_coordinator import try_coordinate
from teatree.core.asking.heal_proof import proved_healed
from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.owner_decision import planning_marker_ticket_pk
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_pull_request import PendingPullRequest
from teatree.core.models.question_actions import AGE_CEILING_RESOLVER
from teatree.core.models.question_repeat import reconcile_folded_answers
from teatree.core.models.ticket_start_record import StartCard
from teatree.core.overlay_url import on_configured_gitlab
from teatree.core.owner_dm.question_ticket import question_source, single_question_ticket_id
from teatree.core.question_heal import HEAL_CHECKS, fold_pending_cards
from teatree.core.review.owner_waits import canonical_wait_subject
from teatree.core.worktree.branch_verdict import branch_is_landed
from teatree.loop.question_subjects import SubjectIndex
from teatree.loop.recovered_repair_halts import REPAIR_HALT_RECOVERED, recovered_lanes, recovered_repair_halts
from teatree.loop.scanners.clear_stall_lookup import live_pr_state_reader
from teatree.types import AdminCardKind
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

#: ``raise_card``'s pending-pr-stuck subject shape (``stuck_pr_notice.ask_owner_about_stuck_pr``).
_PENDING_PR_SUBJECT = re.compile(r"^pending-pr:(\d+)$")

#: How long a pending question may sit before the backstop ESCALATES it — stamped and
#: audited, never dismissed. Past this age a queue has become a graveyard.
AGE_CEILING_DAYS = 3

#: Escalations a row gets before the ladder ends it and drains it STALE — three
#: asks over nine days, after which the question was decided by default.
MAX_ESCALATIONS = 3


class Verdict(StrEnum):
    DRAIN = "drain"
    KEEP = "keep"
    ESCALATE = "escalate"


@dataclass(frozen=True, slots=True)
class Decision:
    verdict: Verdict
    reason: str


@dataclass(frozen=True, slots=True)
class NamedDecision:
    """A verdict and the registry name that reached it — the name IS the audit's resolver."""

    name: str
    decision: Decision


@dataclass(frozen=True, slots=True)
class QuestionReach:
    """Which resolvers can decide one pending row right now."""

    question_id: int
    has_subject: bool
    decisions: dict[str, Verdict]


@dataclass(frozen=True, slots=True)
class DrainReport:
    drained: int
    escalated: int
    #: Rows the age ladder ran out of escalations on and drained STALE.
    expired: int = 0
    folded: int = 0
    reused: int = 0

    def __str__(self) -> str:
        return (
            f"Closed {self.drained} settled cards. Folded {self.folded} duplicate cards. "
            f"Reused {self.reused} previous answers. "
            f"Escalated {self.escalated} unanswered cards. Closed {self.expired} after their final reminder."
        )


@dataclass(frozen=True, slots=True)
class SweepContext:
    """Everything one sweep resolves ONCE, shared by every resolver over every row.

    The clock hoist is correctness, not just cost: a per-row clock read moves the age
    cutoff WITHIN one sweep, so two equally-old rows could decide differently.
    """

    index: SubjectIndex
    now: datetime
    #: pks of the parked rows whose lane has since re-run to completion without them.
    superseded_parked: frozenset[int]
    #: pks of the halt rows whose ticket has since run a phase to success.
    cleared_halts: frozenset[int]
    #: Per healing resolver (``HEAL_CHECKS`` plus ``repair_halt_recovered``), the rows it proved healed and why.
    healed: Mapping[str, Mapping[int, str]]
    settled_pr_subjects: Mapping[int, str]

    @classmethod
    def build(cls, questions: Sequence[DeferredQuestion]) -> "SweepContext":
        index = SubjectIndex.build(questions)
        return cls(
            index=index,
            now=timezone.now(),
            superseded_parked=frozenset(
                proved_healed(
                    "superseded_parked", lambda rows: dict.fromkeys(_superseded_parked_questions(rows), ""), questions
                )
            ),
            cleared_halts=frozenset(
                proved_healed(
                    "cleared_halt", lambda rows: dict.fromkeys(_cleared_halt_questions(rows, index), ""), questions
                )
            ),
            healed={
                **{name: proved_healed(name, check, questions) for name, check in HEAL_CHECKS},
                REPAIR_HALT_RECOVERED: proved_healed(
                    REPAIR_HALT_RECOVERED, lambda rows: recovered_repair_halts(rows, index), questions
                ),
            },
            settled_pr_subjects=proved_healed("settled_pr_subject", _settled_pr_subjects, questions),
        )


Resolver = Callable[[DeferredQuestion, SweepContext], Decision | None]


def _heal_resolver(name: str) -> Resolver:
    """The positive-only resolver over one ``HEAL_CHECKS`` entry: its trigger has healed, DRAIN."""

    def resolve(question: DeferredQuestion, context: SweepContext) -> Decision | None:
        reason = context.healed[name].get(question.pk)
        return None if reason is None else Decision(Verdict.DRAIN, reason)

    return resolve


def _subject_terminal(question: DeferredQuestion, context: SweepContext) -> Decision | None:
    states = context.index.states_for(question)
    if question.audience == DeferredQuestion.Audience.ADMIN_QUESTION or not states:
        return None
    if all(state in Ticket.settled_states() for state in states):
        return Decision(Verdict.DRAIN, f"every subject ticket is terminal ({', '.join(sorted(set(states)))})")
    return Decision(Verdict.KEEP, "a subject ticket is still live")


def _age_ceiling(question: DeferredQuestion, context: SweepContext) -> Decision | None:
    """Climb the ladder one rung per ceiling window, then END it.

    The escalation window is a rate limit, never a terminal state: once the last stamp
    itself aged past the cutoff the row escalated AGAIN, so a question nobody answered
    re-notified every window forever. The bound is what terminates it — and it is
    reached only from the TOP of the ladder, so age alone never dismisses anything: a
    41-day-old row that has never been escalated is escalated first, like any other.
    """
    cutoff = context.now - timedelta(days=AGE_CEILING_DAYS)
    if question.created_at > cutoff:
        return None
    if question.escalated_at is not None and question.escalated_at > cutoff:
        return None
    if question.escalation_count >= MAX_ESCALATIONS:
        if question.audience == DeferredQuestion.Audience.ADMIN_QUESTION and not question.slack_ts:
            return None
        waited = (context.now - question.created_at).days
        return Decision(
            Verdict.DRAIN,
            f"unanswered through {question.escalation_count} escalations over {waited}d — decided by default",
        )
    return Decision(Verdict.ESCALATE, f"pending past the {AGE_CEILING_DAYS}d ceiling with no resolution")


def _halt_trigger_cleared(question: DeferredQuestion, context: SweepContext) -> Decision | None:
    """The halted ticket has since run a phase to SUCCESS — its trigger cannot recur; DRAIN.

    ``_subject_terminal`` drains when the subject is finished and ``_parked_task_superseded``
    when the parked lane re-ran; neither covers "the failure that raised this question can no
    longer happen", because a halt question's only handle on its ticket is its text.

    Positive-only: short of a success NEWER than the question it answers nothing, so it can
    add a drain the FSM state cannot prove but never suppress one.
    """
    if question.pk not in context.cleared_halts:
        return None
    return Decision(Verdict.DRAIN, "the halted ticket has since run a phase to success")


def _parked_task_superseded(question: DeferredQuestion, context: SweepContext) -> Decision | None:
    """The parked lane has since re-run to completion WITHOUT this answer — DRAIN.

    ``parked_task`` is the task whose ``needs_user_input`` stop raised the question,
    and its own status proves nothing: the park runs inside ``Task._advance_ticket``,
    which is reached only AFTER the task is stamped ``COMPLETED``, so every parked
    task is already completed the moment its question is written. A resolver keyed on
    that alone would drain the entire parked backlog on its first tick — which is why
    this one reads supersession instead (see :func:`_superseded_parked_questions` for
    the four guards it has to clear).

    Positive-only: it can only ever ADD a drain, never veto one, so its position ahead
    of :func:`_subject_terminal` cannot change an existing verdict.
    """
    if question.pk not in context.superseded_parked:
        return None
    return Decision(Verdict.DRAIN, "the parked phase has since completed a newer run without this answer")


def _pr_terminal(question: DeferredQuestion, context: SweepContext) -> Decision | None:
    """Every pull request an internal notice concerns is settled — DRAIN; anything else, no decision.

    A narrower fact than :func:`_subject_terminal` and a strictly later one: a ticket
    can sit at ``self_reviewed`` for weeks with its PR already merged, so the FSM state says
    "live" about work that has landed. Where the PRs are all merged or closed, the
    question that guarded them can no longer change anything.

    Positive-only, deliberately. A subject with no PR row at all, or one PR still open,
    returns ``None`` — the guard: uncertainty is KEEP, and this resolver may add
    a drain the ticket state cannot prove but must never suppress one it can.
    """
    if question.audience == DeferredQuestion.Audience.ADMIN_QUESTION:
        return None
    states = context.index.pr_states_for(question)
    if not states or not all(state in PullRequest.SETTLED_STATES for state in states):
        return None
    settled = ", ".join(sorted(set(states)))
    return Decision(Verdict.DRAIN, f"every pull request recorded for the subject is settled ({settled})")


def _link_subject(question: DeferredQuestion) -> str:
    marker = question.dedupe_marker
    if (
        question_source(question)
        or StartCard.is_card(marker)
        or marker.startswith(AdminCardKind.STOPPED_TICKET)
        or planning_marker_ticket_pk(marker) is not None
    ):
        return ""
    evidence = question.evidence
    if not isinstance(evidence, dict):
        return ""
    about = CardSubject.from_evidence(evidence.get("about"))
    if about is not None and about.kind == SubjectKind.MERGE_REQUEST:
        return canonical_wait_subject(about.url)
    subject = evidence.get("subject")
    return (
        canonical_wait_subject(subject)
        if isinstance(subject, str) and subject.strip().startswith(("https://", "http://"))
        else ""
    )


def _settled_pr_subjects(questions: Sequence[DeferredQuestion]) -> dict[int, str]:
    links = {
        row.pk: url
        for row in questions
        if (url := _link_subject(row)) and not (row.dedupe_marker and single_question_ticket_id(row) is not None)
    }
    read_state = live_pr_state_reader()
    settled: dict[str, str] = {}
    for subject in set(links.values()):
        url = subject.removesuffix("/files")
        if (
            (ref := pr_ref_from_url(url))
            and _on_configured_forge(url, ref)
            and (state := read_state(url)) in {PrOpenState.MERGED, PrOpenState.CLOSED}
        ):
            settled[subject] = f"pull request {url} is {state}"
    return {pk: settled[url] for pk, url in links.items() if url in settled}


def _on_configured_forge(url: str, ref: PrRef) -> bool:
    return ref.host == FORGE_HOSTS["github"] if ref.host_kind == "github" else on_configured_gitlab(url)


def _subject_pr_settled(question: DeferredQuestion, context: SweepContext) -> Decision | None:
    reason = context.settled_pr_subjects.get(question.pk)
    return Decision(Verdict.DRAIN, reason) if reason is not None else None


def _pending_pr_landed(question: DeferredQuestion, _context: SweepContext) -> Decision | None:
    """A ``pending-pr-stuck`` card auto-closes once its branch has since landed on its target.

    A ``PendingPullRequest`` row carries no Ticket FK (keyed on ``(repo_path, branch)``
    only), so this reads the branch fact directly rather than going through
    ``SubjectIndex``'s ticket-state resolution. Positive-only, like ``_subject_pr_settled``:
    short of a landed verdict it answers ``None`` (KEEP) rather than drain. ``row is None``
    (the obligation already settled some other way) is left to
    ``stuck_pr_notice.settle_discharged_stuck_pr_notices``, not re-decided here.
    """
    subject = question.evidence.get("subject")
    if not isinstance(subject, str) or not (match := _PENDING_PR_SUBJECT.match(subject)):
        return None
    row = PendingPullRequest.objects.filter(pk=int(match.group(1))).first()
    if row is None or not branch_is_landed(row.repo_path, row.branch):
        return None
    return Decision(Verdict.DRAIN, f"{row.branch} has since landed on its target")


def _superseded_parked_questions(questions: Sequence[DeferredQuestion]) -> frozenset[int]:
    """The parked rows whose ``(ticket, phase)`` lane has since completed a NEWER run.

    Resolved once per sweep, in three queries, because the per-row answer needs the
    LATEST completed task of each lane rather than any of them. Four guards, each of
    which fails toward keeping the question:

    * there IS a later completed run of the same ``(ticket, phase)`` — no newer run
        means the lane is still where the question left it;
    * it is not a resume chained off the parked task itself, which only exists once
        the question has been answered;
    * it carries no pending question of its own — a newer run that ALSO parked is the
        lane repeating itself, not moving past it;
    * it was created after the question, so an in-flight sibling that happened to
        finish later cannot stand in for a re-run.
    """
    parked = {q.pk: q for q in questions if q.parked_task_id is not None}
    if not parked:
        return frozenset()

    tasks = {task.pk: task for task in Task.objects.filter(pk__in={q.parked_task_id for q in parked.values()})}
    still_parked = set(
        DeferredQuestion.objects.filter(
            answered_at__isnull=True, dismissed_at__isnull=True, parked_task__isnull=False
        ).values_list("parked_task_id", flat=True)
    )
    latest_run: dict[tuple[int, str], Task] = {}
    for task in Task.objects.filter(
        ticket_id__in={t.ticket_id for t in tasks.values()},
        status=Task.Status.COMPLETED,
    ):
        lane = (task.ticket_id, task.phase)
        if lane not in latest_run or task.pk > latest_run[lane].pk:
            latest_run[lane] = task

    return frozenset(
        pk
        for pk, question in parked.items()
        if _lane_moved_on(question, tasks.get(question.parked_task_id), latest_run, still_parked)
    )


def _cleared_halt_questions(questions: Sequence[DeferredQuestion], index: SubjectIndex) -> frozenset[int]:
    """The halt rows whose halted ``(ticket, phase)`` lane recovered with a success newer than the question.

    The halted phase is the one of the ticket's newest failure at or before the question; a halt with none names
    no lane and is kept. An earlier success is what the ticket did before it got stuck, never its recovery.
    """
    halted = {
        q.pk: (q.created_at, ticket) for q in questions if (ticket := index.halt_marker_tickets.get(q.pk)) is not None
    }
    if not halted:
        return frozenset()
    tickets = {ticket for _created, ticket in halted.values()}
    recovered = recovered_lanes(tickets)
    started: dict[int, datetime] = {}
    failures: dict[int, list[tuple[datetime, int, str]]] = defaultdict(list)
    for pk, ticket, phase, started_at, outcome in (
        TaskAttempt.objects.effective()
        .filter(task__ticket_id__in=tickets, outcome__in=(TaskAttempt.Outcome.SUCCESS, *TaskAttempt.FAILED_OUTCOMES))
        .values_list("pk", "task__ticket_id", "task__phase", "started_at", "outcome")
    ):
        started[pk] = started_at
        if outcome in TaskAttempt.FAILED_OUTCOMES:
            failures[ticket].append((started_at, pk, normalize_phase(phase)))
    cleared: set[int] = set()
    for pk, (created_at, ticket) in halted.items():
        before = [failure for failure in failures[ticket] if failure[0] <= created_at]
        success = recovered.get((ticket, max(before)[2])) if before else None
        if success is not None and started[success] > created_at:
            cleared.add(pk)
    return frozenset(cleared)


def _lane_moved_on(
    question: DeferredQuestion,
    parked: Task | None,
    latest_run: dict[tuple[int, str], Task],
    still_parked: set[int],
) -> bool:
    if parked is None:
        return False
    newest = latest_run.get((parked.ticket_id, parked.phase))
    if newest is None or newest.pk <= parked.pk or newest.pk in still_parked:
        return False
    if newest.parent_task_id == parked.pk:
        return False
    return newest.created_at is not None and newest.created_at > question.created_at


#: Resolvers that decide from the question's SUBJECT — the only stage that may drain.
#: The positive-only resolvers run FIRST: each answers ``None`` on anything short
#: of proof, so they can only add a drain to what ``subject_terminal`` already decides.
SUBJECT_RESOLVERS: tuple[tuple[str, Resolver], ...] = (
    *((name, _heal_resolver(name)) for name, _check in HEAL_CHECKS),
    ("halt_trigger_cleared", _halt_trigger_cleared),
    (REPAIR_HALT_RECOVERED, _heal_resolver(REPAIR_HALT_RECOVERED)),
    ("parked_task_superseded", _parked_task_superseded),
    ("subject_pr_settled", _subject_pr_settled),
    ("pending_pr_landed", _pending_pr_landed),
    ("pr_terminal", _pr_terminal),
    ("subject_terminal", _subject_terminal),
)
#: Resolvers that guarantee a state transition on a row the subject stage left pending.
BACKSTOP_RESOLVERS: tuple[tuple[str, Resolver], ...] = ((AGE_CEILING_RESOLVER, _age_ceiling),)


def drain_pending_questions(rows: Iterable[DeferredQuestion] | None = None) -> DrainReport:
    """Resolve what is mechanically decidable in the pending backlog; escalate the rest.

    Drains a row on a ``DRAIN`` verdict from either stage — the subject stage's, or the
    backstop's own once the age ladder runs out of escalations — and escalates whatever
    the backstop rules past the ceiling. Every drain names the resolver that decided it
    in the audit row, so an automated dismissal is never mistaken for a human's.
    Each counter records a transition this sweep committed. Replaying a snapshot after
    an answer, dismissal or escalation leaves that transition out of the report.
    """
    reconcile_folded_answers(DeferredQuestion)
    pending = list(DeferredQuestion.pending() if rows is None else rows)
    if not pending:
        return DrainReport(drained=0, escalated=0)
    context = SweepContext.build(pending)
    drained = escalated = expired = reused = 0
    for question in pending:
        decision = _first_decision(SUBJECT_RESOLVERS, question, context)
        from_subject = decision is not None and decision.decision.verdict is Verdict.DRAIN
        if not from_subject:
            coordinated = try_coordinate(question)
            if coordinated is not False:
                reused += coordinated is True
                continue
            decision = _first_decision(BACKSTOP_RESOLVERS, question, context)
        if decision is None:
            continue
        if decision.decision.verdict is Verdict.ESCALATE:
            escalated += question.mark_escalated(decision.decision.reason)
        elif decision.decision.verdict is Verdict.DRAIN and question.mark_stale(
            decision.decision.reason, resolver_id=decision.name
        ):
            if from_subject:
                drained += 1
            else:
                expired += 1
    folded = fold_pending_cards(pending)
    report = DrainReport(drained=drained, escalated=escalated, expired=expired, folded=len(folded), reused=reused)
    if drained or escalated or expired or folded or reused:
        logging.getLogger(__name__).info("%s", report)
    return report


def question_reachability() -> list[QuestionReach]:
    """Per pending row, the verdict every registered resolver can reach right now.

    An empty ``decisions`` map is the gap made visible: no automated resolver can
    say anything about that row, so it can only ever be cleared by a human.
    """
    pending = list(DeferredQuestion.pending())
    if not pending:
        return []
    context = SweepContext.build(pending)
    return [
        QuestionReach(
            question_id=question.pk,
            has_subject=context.index.states_for(question) is not None,
            decisions={
                name: decision.verdict
                for name, resolver in (*SUBJECT_RESOLVERS, *BACKSTOP_RESOLVERS)
                if (decision := resolver(question, context)) is not None
            },
        )
        for question in pending
    ]


def _first_decision(
    resolvers: Sequence[tuple[str, Resolver]], question: DeferredQuestion, context: SweepContext
) -> "NamedDecision | None":
    for name, resolver in resolvers:
        decision = resolver(question, context)
        if decision is not None:
            return NamedDecision(name=name, decision=decision)
    return None
